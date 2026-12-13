"""Outgoing events (webhooks) and the MCP handoff: the signed request, which
events go where, retries and giving up, and the handoff call over HTTP.

Endpoints are an httpx.MockTransport; the MCP client pieces are stubs."""

import asyncio
import hashlib
import hmac
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import mcp
import mcp.client.streamable_http as streamable_http
import pytest

from sellbird import events, handoff
from sellbird.config import HandoffConfig, WebhookConfig
from tests.helpers.backend_channels import Recorder, route_httpx
from tests.helpers.db import execute, one, rows

SECRET = "whsec-for-tests-only"
URL = "https://hooks.example.com/sellbird"


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("SELLBIRD_WEBHOOK_SECRET", SECRET)


def webhooks(*endpoints):
    return SimpleNamespace(webhooks=list(endpoints) or [WebhookConfig(url=URL)])


async def listening_then_event(state, config, client=None):
    """The endpoint is known first (events before it are never sent), then one event."""
    await events.deliver_pending(config, state, client=client or _NoCalls())
    return await state.record_event("lead.created", {"person": {"email": "pat@example.com"}})


class _NoCalls:
    async def post(self, *a, **k):
        raise AssertionError("nothing is due yet")


def deliveries(state):
    return rows(
        state,
        "SELECT status, attempts, response_status, error, next_attempt_at FROM event_deliveries",
    )


def past_due(state):
    execute(state, "UPDATE event_deliveries SET next_attempt_at = '2000-01-01T00:00:00'")


# ── The request ──


@pytest.mark.asyncio
async def test_a_delivery_is_signed_exactly_as_the_docs_describe(state, monkeypatch):
    event_id = await listening_then_event(state, webhooks())
    recorder = Recorder(204)
    built = route_httpx(monkeypatch, recorder.transport)

    report = await events.deliver_pending(webhooks(), state)

    assert report == {"delivered": 1, "failed": 0, "skipped": 0}
    assert built[0]["timeout"] == 10.0 and built[0]["follow_redirects"] is False
    [request] = recorder.requests
    assert (request.method, str(request.url)) == ("POST", URL)
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["User-Agent"] == "Sellbird-Webhooks/1"
    assert request.headers["Sellbird-Event"] == "lead.created"
    assert request.headers["Sellbird-Delivery"] == event_id
    parts = dict(p.split("=", 1) for p in request.headers["Sellbird-Signature"].split(","))
    raw = request.content
    expected = hmac.new(SECRET.encode(), parts["t"].encode() + b"." + raw, hashlib.sha256)
    assert parts["v1"] == expected.hexdigest()
    sent = json.loads(raw)
    assert set(sent) == {"id", "type", "created_at", "api_version", "data"}
    assert sent["data"] == {"person": {"email": "pat@example.com"}}
    assert deliveries(state) == [
        {
            "status": "delivered",
            "attempts": 1,
            "response_status": 204,
            "error": "",
            "next_attempt_at": None,
        }
    ]


def test_a_signature_older_than_five_minutes_or_garbled_is_refused():
    body = b'{"id":"e1"}'
    header = events.sign(SECRET, body, timestamp=1_000_000)
    assert events.verify_signature(SECRET, body, header, now=1_000_000 + 300)
    assert not events.verify_signature(SECRET, body, header, now=1_000_000 + 301)
    assert not events.verify_signature(SECRET, body, "t=soon,v1=abc", now=1_000_000)
    assert not events.verify_signature(SECRET, body, "", now=1_000_000)


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed_and_is_retried_later(state, monkeypatch):
    await listening_then_event(state, webhooks())
    recorder = Recorder(httpx.Response(302, headers={"Location": "https://elsewhere.example/x"}))
    route_httpx(monkeypatch, recorder.transport)

    assert (await events.deliver_pending(webhooks(), state))["failed"] == 1

    assert [str(r.url) for r in recorder.requests] == [URL]
    [row] = deliveries(state)
    assert (row["status"], row["response_status"], row["error"]) == (
        "retrying",
        302,
        "answered 302",
    )


@pytest.mark.asyncio
async def test_no_answer_is_recorded_as_status_zero(state, monkeypatch):
    await listening_then_event(state, webhooks())
    route_httpx(monkeypatch, Recorder(httpx.ReadTimeout).transport)

    await events.deliver_pending(webhooks(), state)

    [row] = deliveries(state)
    assert (row["status"], row["response_status"], row["error"]) == (
        "retrying",
        0,
        "ReadTimeout",
    )


# ── Retries ──


@pytest.mark.asyncio
async def test_a_failing_endpoint_is_retried_on_schedule_then_given_up(state, monkeypatch):
    await listening_then_event(state, webhooks())
    recorder = Recorder(500)
    route_httpx(monkeypatch, recorder.transport)

    for attempt, minutes in enumerate(events.RETRY_MINUTES, start=1):
        before = datetime.now(UTC).replace(tzinfo=None)
        assert (await events.deliver_pending(webhooks(), state))["failed"] == 1
        [row] = deliveries(state)
        assert (row["status"], row["attempts"], row["response_status"]) == (
            "retrying",
            attempt,
            500,
        )
        wait = datetime.fromisoformat(row["next_attempt_at"]) - before
        assert timedelta(minutes=minutes) <= wait < timedelta(minutes=minutes, seconds=5)
        # Not due yet: the next pass leaves it alone.
        assert (await events.deliver_pending(webhooks(), state))["failed"] == 0
        past_due(state)

    assert (await events.deliver_pending(webhooks(), state))["failed"] == 1
    [row] = deliveries(state)
    assert (row["status"], row["attempts"], row["next_attempt_at"]) == (
        "failed",
        events.MAX_ATTEMPTS,
        None,
    )
    past_due(state)
    await events.deliver_pending(webhooks(), state)
    assert len(recorder.requests) == events.MAX_ATTEMPTS == 8


@pytest.mark.asyncio
async def test_one_failing_endpoint_does_not_hold_up_another(state, monkeypatch):
    monkeypatch.setenv("CRM_SECRET", "another-secret")
    down = WebhookConfig(url="https://down.example.com/in")
    crm = WebhookConfig(url="https://crm.example.com/in", secret_env="CRM_SECRET")
    config = webhooks(down, crm)
    await listening_then_event(state, config)

    def answer(request):
        return httpx.Response(503 if request.url.host == "down.example.com" else 200)

    recorder = Recorder(answer)
    route_httpx(monkeypatch, recorder.transport)

    assert await events.deliver_pending(config, state) == {
        "delivered": 1,
        "failed": 1,
        "skipped": 0,
    }
    found = rows(state, "SELECT endpoint, status FROM event_deliveries ORDER BY status")
    assert found == [
        {"endpoint": events.endpoint_key(crm.url), "status": "delivered"},
        {"endpoint": events.endpoint_key(down.url), "status": "retrying"},
    ]
    crm_request = next(r for r in recorder.requests if r.url.host == "crm.example.com")
    assert events.verify_signature(
        "another-secret", crm_request.content, crm_request.headers["Sellbird-Signature"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint,why",
    [
        (WebhookConfig(url="https://user:pw@hooks.example.com/in"), "username or password"),
        (WebhookConfig(url=URL, events=["lead.deleted"]), "unknown events: lead.deleted"),
        (WebhookConfig(url="http://hooks.example.com/in"), "must start with https://"),
        (WebhookConfig(url="ftp://hooks.example.com/in"), "not a web address"),
    ],
)
async def test_an_endpoint_that_cannot_be_trusted_is_skipped(state, monkeypatch, endpoint, why):
    recorder = Recorder(200)
    route_httpx(monkeypatch, recorder.transport)
    await state.record_event("lead.created", {"person": {}})

    assert why in events.endpoint_problem(endpoint)
    assert (await events.deliver_pending(webhooks(endpoint), state))["skipped"] == 1
    assert recorder.requests == [] and deliveries(state) == []


def test_plain_http_is_allowed_only_to_this_machine():
    assert events.endpoint_problem(WebhookConfig(url="http://localhost:8080/in")) == ""
    assert events.endpoint_problem(WebhookConfig(url="http://127.0.0.1:8080/in")) == ""


def test_a_stored_event_with_a_garbled_payload_goes_out_with_no_data():
    sent = events.envelope({"id": "e1", "type": "lead.created", "payload_json": "{garbled"})
    assert sent["data"] == {} and sent["api_version"] == events.API_VERSION


# ── Right away, from the dashboard ──


@pytest.fixture
def background(monkeypatch) -> set:
    """The background passes this test starts, and only those: a fresh set in
    place of the module's, so no other test's task is gathered here."""
    tasks: set = set()
    monkeypatch.setattr(events, "_background", tasks)
    return tasks


@pytest.mark.asyncio
async def test_deliver_soon_sends_in_the_background(state, monkeypatch, background):
    await listening_then_event(state, webhooks())
    recorder = Recorder(200)
    route_httpx(monkeypatch, recorder.transport)

    assert events.deliver_soon(webhooks(), state) is None
    assert len(background) == 1
    await asyncio.gather(*list(background))

    assert len(recorder.requests) == 1
    assert one(state, "SELECT status FROM event_deliveries")["status"] == "delivered"
    assert background == set(), "a finished pass is let go"


@pytest.mark.asyncio
async def test_a_background_failure_is_only_logged(state, monkeypatch, background, caplog):
    async def broken(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(events, "deliver_pending", broken)
    caplog.set_level(logging.WARNING, logger="sellbird.events")

    events.deliver_soon(webhooks(), state)
    [task] = background
    assert await asyncio.gather(task, return_exceptions=True) == [None]  # nothing raised

    assert [(r.name, r.levelno, r.getMessage()) for r in caplog.records] == [
        ("sellbird.events", logging.WARNING, "Events: background delivery failed: RuntimeError")
    ]


def test_deliver_soon_without_a_loop_or_endpoints_does_nothing(state, background):
    events.deliver_soon(SimpleNamespace(webhooks=[]), state)
    events.deliver_soon(webhooks(), state)  # no running loop: the heartbeat catches up
    assert background == set()


# ── The MCP handoff over HTTP ──


class Mcp:
    """The MCP client pieces call_tool uses, recording what it was given."""

    def __init__(self, result=None, fail=None):
        self.result = result or SimpleNamespace(
            content=[SimpleNamespace(text="Booked: https://book.example.com/pat")], is_error=False
        )
        self.fail = fail
        self.seen: dict = {}

    def install(self, monkeypatch):
        recorder = self

        @asynccontextmanager
        async def http_client(headers=None, **kwargs):
            recorder.seen["headers"] = headers
            yield "http-client"

        @asynccontextmanager
        async def streamable(url, http_client=None, **kwargs):
            if recorder.fail:
                raise recorder.fail
            recorder.seen["url"] = url
            recorder.seen["http_client"] = http_client
            yield ("read", "write")

        class Session:
            def __init__(self, read, write):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def initialize(self):
                recorder.seen["initialized"] = True

            async def call_tool(self, name, arguments, read_timeout_seconds=None):
                recorder.seen["call"] = (name, arguments, read_timeout_seconds)
                return recorder.result

        monkeypatch.setattr(streamable_http, "create_mcp_http_client", http_client)
        monkeypatch.setattr(streamable_http, "streamable_http_client", streamable)
        monkeypatch.setattr(mcp, "ClientSession", Session)
        return self


def handoff_config(**fields):
    base = {"mcp_url": "https://tools.example.com/mcp", "tool": "create_booking"}
    return HandoffConfig(**{**base, **fields})


@pytest.mark.asyncio
async def test_the_handoff_calls_the_tool_with_the_bearer_token(monkeypatch):
    fake = Mcp().install(monkeypatch)
    h = handoff_config(token_env="TOOLS_TOKEN")

    outcome = await handoff.call_tool(h, {"email": "pat@example.com"}, env={"TOOLS_TOKEN": " t1 "})

    assert outcome == {"ok": True, "result": "Booked: https://book.example.com/pat"}
    assert fake.seen["headers"] == {"Authorization": "Bearer t1"}
    assert fake.seen["url"] == "https://tools.example.com/mcp"
    assert fake.seen["http_client"] == "http-client" and fake.seen["initialized"]
    assert fake.seen["call"] == ("create_booking", {"email": "pat@example.com"}, 60.0)


@pytest.mark.asyncio
async def test_without_a_token_no_authorization_header_is_sent(monkeypatch):
    fake = Mcp().install(monkeypatch)
    assert (await handoff.call_tool(handoff_config(), {}, env={}))["ok"]
    assert fake.seen["headers"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), TimeoutError()])
async def test_an_unreachable_handoff_server_is_reported_never_raised(monkeypatch, failure):
    Mcp(fail=failure).install(monkeypatch)
    outcome = await handoff.call_tool(handoff_config(), {}, env={})
    assert outcome == {
        "ok": False,
        "error": f"couldn't reach the handoff server ({type(failure).__name__})",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,outcome",
    [
        (
            SimpleNamespace(content=[], structured_content={"link": "x"}, is_error=False),
            {"ok": True, "result": "{'link': 'x'}"},
        ),
        (
            SimpleNamespace(content=[], is_error=True),
            {"ok": False, "error": "create_booking returned an error"},
        ),
        (
            SimpleNamespace(content=[SimpleNamespace(text="y" * 5000)], is_error=False),
            {"ok": True, "result": "y" * handoff.MAX_RESULT_CHARS},
        ),
    ],
    ids=["structured_only", "error_without_text", "long_answer"],
)
async def test_what_the_tool_answers_comes_back_as_text(monkeypatch, result, outcome):
    Mcp(result=result).install(monkeypatch)
    assert await handoff.call_tool(handoff_config(), {}, env={}) == outcome


@pytest.mark.asyncio
async def test_hand_off_fills_nested_arguments_from_the_person(monkeypatch):
    fake = Mcp().install(monkeypatch)
    config = SimpleNamespace(
        handoff=handoff_config(
            arguments={
                "customer": {"email": "{email}", "name": "{first_name} {last_name}"},
                "tags": ["{company}", 3],
                "priority": 2,
                "note": "{unknown}",
            }
        ),
        product=SimpleNamespace(offer=SimpleNamespace(entry="a free audit")),
    )
    prospect = SimpleNamespace(
        first_name="Pat",
        last_name="Example",
        email="pat@example.com",
        title="Owner",
        company="Example Co",
    )

    outcome = await handoff.hand_off(config, prospect, None, "Yes please!")

    expected = {
        "customer": {"email": "pat@example.com", "name": "Pat Example"},
        "tags": ["Example Co", 3],
        "priority": 2,
        "note": "",
    }
    assert outcome["ok"] and outcome["tool"] == "create_booking"
    assert outcome["arguments"] == expected == fake.seen["call"][1]
    assert await handoff.hand_off(SimpleNamespace(), prospect, None, "Yes") is None
