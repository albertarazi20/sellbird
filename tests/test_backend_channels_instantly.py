"""Instantly (the legacy sender): the exact requests, how each kind of answer
comes back, and what a deploy or a failed read leaves in the database.

Every request goes to an httpx.MockTransport; no test reaches Instantly."""

import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from sellbird.integrations import instantly
from sellbird.integrations.instantly import InstantlyClient
from sellbird.models.campaign import Campaign, EmailStep
from tests.helpers.backend_channels import (
    Recorder,
    add_person,
    channel_config,
    channel_env,
    route_httpx,
)
from tests.helpers.db import actions, one, rows
from tests.helpers.outbox import StubBrain

KEY = "test-instantly-key-123"
API = "/api/v2"


@pytest.fixture
def waits(monkeypatch):
    """Backoff waits are recorded, never slept; jitter is its midpoint."""
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(instantly, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(instantly, "random", SimpleNamespace(uniform=lambda a, b: (a + b) / 2))
    return slept


def routed(monkeypatch, *answers) -> Recorder:
    recorder = Recorder(*answers)
    route_httpx(monkeypatch, recorder.transport)
    return recorder


def body(request: httpx.Request):
    return json.loads(request.content) if request.content else None


# ── The requests ──

ENDPOINTS = [
    (
        lambda c: c.create_campaign("Spring outreach"),
        "POST",
        "/campaigns",
        {"name": "Spring outreach", "stop_for_company": True},
        {},
    ),
    (lambda c: c.get_campaign("cmp-1"), "GET", "/campaigns/cmp-1", None, {}),
    (lambda c: c.list_campaigns(limit=25), "GET", "/campaigns", None, {"limit": "25"}),
    (
        lambda c: c.update_campaign_schedule("cmp-1", {"timezone": "America/Chicago"}),
        "PATCH",
        "/campaigns/cmp-1",
        {"schedule": {"timezone": "America/Chicago"}},
        {},
    ),
    (lambda c: c.activate_campaign("cmp-1"), "POST", "/campaigns/cmp-1/activate", None, {}),
    (lambda c: c.pause_campaign("cmp-1"), "POST", "/campaigns/cmp-1/pause", None, {}),
    (
        lambda c: c.set_campaign_emails("cmp-1", [{"subject": "Hi", "body": "B", "wait": 0}]),
        "POST",
        "/campaigns/cmp-1/emails",
        {"sequences": [[{"subject": "Hi", "body": "B", "wait": 0}]]},
        {},
    ),
    (
        lambda c: c.add_leads("cmp-1", [{"email": "pat@example.com"}]),
        "POST",
        "/leads",
        {"campaign_id": "cmp-1", "leads": [{"email": "pat@example.com"}]},
        {},
    ),
    (lambda c: c.get_lead("pat@example.com"), "GET", "/leads", None, {"email": "pat@example.com"}),
    (
        lambda c: c.get_campaign_emails_sent("cmp-1", limit=10),
        "GET",
        "/emails",
        None,
        {"campaign_id": "cmp-1", "limit": "10"},
    ),
    (lambda c: c.get_replies("cmp-1"), "GET", "/emails/replies", None, {"campaign_id": "cmp-1"}),
    (lambda c: c.get_replies(), "GET", "/emails/replies", None, {}),
    (
        lambda c: c.send_reply("uuid-1", "Thanks, Tuesday works."),
        "POST",
        "/emails/reply",
        {"reply_to_uuid": "uuid-1", "body": "Thanks, Tuesday works."},
        {},
    ),
    (lambda c: c.get_campaign_analytics("cmp-1"), "GET", "/campaigns/cmp-1/analytics", None, {}),
    (lambda c: c.list_accounts(), "GET", "/accounts", None, {}),
    (lambda c: c.check_warmup_status("acc-1"), "GET", "/accounts/acc-1/warmup", None, {}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("call,method,path,sent,params", ENDPOINTS)
async def test_each_call_builds_the_documented_request(
    monkeypatch, call, method, path, sent, params
):
    recorder = routed(monkeypatch, {"id": "x", "items": []})

    await call(InstantlyClient(KEY))

    [request] = recorder.requests
    assert request.method == method
    assert (request.url.scheme, request.url.host) == ("https", "api.instantly.ai")
    assert request.url.path == API + path
    assert dict(request.url.params) == params
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert request.headers["Content-Type"] == "application/json"
    assert body(request) == sent


@pytest.mark.asyncio
async def test_the_client_has_explicit_timeouts(monkeypatch):
    built = route_httpx(monkeypatch, Recorder({}).transport)
    await InstantlyClient(KEY).get_campaign("cmp-1")
    timeout = built[0]["timeout"]
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (10.0, 30.0, 30.0, 10.0)


@pytest.mark.asyncio
async def test_no_key_sends_nothing_and_no_leads_upload_nothing(monkeypatch):
    recorder = routed(monkeypatch, {})
    assert await InstantlyClient("").create_campaign("x") is None
    assert await InstantlyClient(KEY).add_leads("cmp-1", []) == {}
    assert recorder.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer,expected",
    [
        ([{"id": "a"}], [{"id": "a"}]),
        ({"items": [{"id": "a"}]}, [{"id": "a"}]),
        ({"data": [{"id": "a"}]}, [{"id": "a"}]),
        ({"items": "not a list"}, []),
        (httpx.Response(204), []),
    ],
)
async def test_lists_come_back_as_lists_whatever_their_shape(monkeypatch, answer, expected):
    routed(monkeypatch, answer)
    assert await InstantlyClient(KEY).list_accounts() == expected


# ── Answers ──


@pytest.mark.asyncio
async def test_a_rate_limit_waits_as_long_as_retry_after_asks_capped(monkeypatch, waits):
    recorder = routed(
        monkeypatch,
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.Response(429, headers={"Retry-After": "120"}),
        httpx.Response(429, headers={"Retry-After": "soon"}),
        {"id": "cmp-1"},
    )

    assert await InstantlyClient(KEY).get_campaign("cmp-1") == {"id": "cmp-1"}
    assert len(recorder.requests) == 4
    # 7 s + jitter; capped at 30 s; an unreadable value falls back to backoff (2**2 s)
    assert waits == [7.5, 30.5, 4.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_server_errors_back_off_then_give_up_as_none(monkeypatch, waits, status):
    recorder = routed(monkeypatch, status)

    assert await InstantlyClient(KEY).get_campaign("cmp-1") is None
    assert len(recorder.requests) == instantly.MAX_RETRIES + 1
    assert waits == [1.0, 2.0, 4.0, 8.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
async def test_a_refused_or_expired_key_is_not_retried(monkeypatch, waits, status):
    recorder = routed(monkeypatch, httpx.Response(status, json={"error": "invalid"}))

    assert await InstantlyClient(KEY).get_campaign("cmp-1") is None
    assert len(recorder.requests) == 1 and waits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout])
async def test_a_network_failure_on_a_read_is_retried_then_none(monkeypatch, waits, failure):
    recorder = routed(monkeypatch, failure)

    assert await InstantlyClient(KEY).list_campaigns() == []
    assert len(recorder.requests) == instantly.MAX_RETRIES + 1
    assert len(waits) == instantly.MAX_RETRIES


@pytest.mark.asyncio
async def test_a_network_failure_that_clears_returns_the_answer(monkeypatch, waits):
    routed(monkeypatch, httpx.ConnectError, {"items": [{"id": "acc-1"}]})
    assert await InstantlyClient(KEY).list_accounts() == [{"id": "acc-1"}]
    assert waits == [1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer,expected",
    [
        (httpx.Response(200, text="<html>maintenance</html>"), None),  # not JSON
        (httpx.Response(200, json=42), None),  # JSON, but not an object or list
        (httpx.Response(200, json="ok"), None),
        (httpx.Response(204), {}),
        (httpx.Response(200, content=b""), {}),
    ],
)
async def test_malformed_answers_are_none_never_a_crash(monkeypatch, answer, expected):
    routed(monkeypatch, answer)
    assert await InstantlyClient(KEY).get_campaign("cmp-1") == expected


@pytest.mark.asyncio
async def test_the_key_never_reaches_the_log(monkeypatch, waits, caplog):
    caplog.set_level(logging.WARNING, logger="sellbird.instantly")
    routed(monkeypatch, httpx.Response(401, text=f"bad key {KEY}"))

    await InstantlyClient(KEY).get_campaign("cmp-1")

    assert "***REDACTED***" in caplog.text and KEY not in caplog.text
    assert InstantlyClient(KEY)._redact("") == ""
    assert InstantlyClient("")._redact("text") == "text"


# A POST is never retried after a failure that may come after Instantly
# acted on it (a read timeout, a gateway error), so one reply can't go out
# twice and no second campaign is created. The same rule as elsewhere:
# "Never create a duplicate" (sender._deploy_campaign); Graph's final send is
# never repeated after a 503 (microsoft._request_url).
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call,path",
    [
        (lambda c: c.send_reply("uuid-1", "Thanks, Tuesday works."), "/emails/reply"),
        (lambda c: c.create_campaign("Spring outreach"), "/campaigns"),
        (lambda c: c.add_leads("cmp-1", [{"email": "pat@example.com"}]), "/leads"),
    ],
    ids=["send_reply", "create_campaign", "add_leads"],
)
@pytest.mark.parametrize("first", [httpx.ReadTimeout, 504], ids=["read_timeout", "504"])
async def test_a_post_that_may_have_landed_is_not_sent_again(monkeypatch, waits, call, path, first):
    recorder = routed(monkeypatch, first, {"id": "x"})

    await call(InstantlyClient(KEY))

    assert recorder.calls().count(("POST", API + path)) == 1


@pytest.mark.asyncio
async def test_a_rate_limited_post_is_retried_because_it_never_landed(monkeypatch, waits):
    recorder = routed(monkeypatch, 429, {"id": "reply-1"})
    assert await InstantlyClient(KEY).send_reply("uuid-1", "Thanks.") == {"id": "reply-1"}
    assert len(recorder.requests) == 2


# ── The sender's deploy: what lands in the database ──


def _instantly_config(max_daily_sends=50):
    config = channel_config(provider="instantly", require_approval=False)
    config.channels.email.max_daily_sends = max_daily_sends
    return config


async def _draft_campaign(state, prospect_ids) -> Campaign:
    campaign = Campaign(
        id="",
        name="Spring outreach",
        channel="email",
        sequence=[
            EmailStep(step=1, subject="A quick question", body="Short note. Question?"),
            EmailStep(step=2, subject="Following up", body="One more thought.", delay_days=3),
        ],
        prospect_ids=prospect_ids,
        status="draft",
    )
    campaign.id = await state.add_campaign(campaign)
    return campaign


class InstantlyApi:
    """A fake Instantly that answers each call; ``refuse`` maps a path suffix to a status."""

    def __init__(self):
        self.refuse: dict[str, int] = {}

    def __call__(self, request: httpx.Request):
        for suffix, status in self.refuse.items():
            if request.url.path.endswith(suffix):
                return httpx.Response(status, json={"error": "refused"})
        if request.url.path == API + "/campaigns":
            return httpx.Response(200, json={"id": "cmp-remote-1"})
        return httpx.Response(200, json={"ok": True})


def _campaign_row(state, campaign_id) -> dict:
    return one(
        state, "SELECT status, instantly_campaign_id FROM campaigns WHERE id = ?", (campaign_id,)
    )


def _sender(state, config):
    from sellbird.agents.sender import Sender

    return Sender(brain=None, state=state, config=config, env=channel_env(KEY))


@pytest.mark.asyncio
async def test_a_campaign_deploys_once_and_the_rows_say_so(state, monkeypatch):
    api = InstantlyApi()
    recorder = routed(monkeypatch, api)
    pat = await add_person(state, "pat@example.com")
    lee = await add_person(state, "lee@example.net", first="Lee", company="Sample LLC")
    campaign = await _draft_campaign(state, [pat, lee])

    await _sender(state, _instantly_config()).run()

    assert recorder.calls() == [
        ("POST", API + "/campaigns"),
        ("POST", API + "/campaigns/cmp-remote-1/emails"),
        ("POST", API + "/leads"),
        ("POST", API + "/campaigns/cmp-remote-1/activate"),
    ]
    leads = body(recorder.requests[2])
    assert leads["campaign_id"] == "cmp-remote-1"
    assert sorted(lead["email"] for lead in leads["leads"]) == [
        "lee@example.net",
        "pat@example.com",
    ]
    row = one(
        state, "SELECT status, instantly_campaign_id FROM campaigns WHERE id = ?", (campaign.id,)
    )
    assert row == {"status": "active", "instantly_campaign_id": "cmp-remote-1"}
    statuses = rows(state, "SELECT status FROM prospects WHERE id IN (?, ?)", (pat, lee))
    assert [r["status"] for r in statuses] == ["contacted", "contacted"]
    [logged] = actions(state, "send_campaign")
    assert logged.details["leads_added"] == 2

    # The next cycle finds nothing to deploy: no second campaign at Instantly.
    await _sender(state, _instantly_config()).run()
    assert len(recorder.requests) == 4


@pytest.mark.asyncio
async def test_a_failed_activation_resumes_without_a_second_campaign_or_upload(state, monkeypatch):
    api = InstantlyApi()
    api.refuse["/activate"] = 400
    recorder = routed(monkeypatch, api)
    pat = await add_person(state, "pat@example.com")
    campaign = await _draft_campaign(state, [pat])

    await _sender(state, _instantly_config()).run()

    # The remote id is kept at once and the lead marked contacted before
    # activation, so a retry can neither recreate nor re-upload.
    row = one(
        state, "SELECT status, instantly_campaign_id FROM campaigns WHERE id = ?", (campaign.id,)
    )
    assert row == {"status": "draft", "instantly_campaign_id": "cmp-remote-1"}
    assert one(state, "SELECT status FROM prospects WHERE id = ?", (pat,))["status"] == "contacted"
    assert actions(state, "send_campaign") == []

    api.refuse.clear()
    recorder.requests.clear()
    await _sender(state, _instantly_config()).run()

    assert ("POST", API + "/campaigns") not in recorder.calls()
    assert ("POST", API + "/leads") not in recorder.calls()
    assert ("POST", API + "/campaigns/cmp-remote-1/activate") in recorder.calls()
    assert _campaign_row(state, campaign.id)["status"] == "active"


@pytest.mark.asyncio
async def test_the_daily_cap_limits_how_many_leads_go_up(state, monkeypatch):
    recorder = routed(monkeypatch, InstantlyApi())
    ids = [await add_person(state, f"person{i}@example.com", first=f"Pat{i}") for i in range(3)]
    await _draft_campaign(state, ids)

    await _sender(state, _instantly_config(max_daily_sends=2)).run()

    [upload] = [r for r in recorder.requests if r.url.path == API + "/leads"]
    assert len(body(upload)["leads"]) == 2
    contacted = rows(state, "SELECT id FROM prospects WHERE status = 'contacted'")
    assert len(contacted) == 2
    assert len(rows(state, "SELECT id FROM prospects WHERE status = 'new'")) == 1


@pytest.mark.asyncio
async def test_a_refused_campaign_create_changes_nothing(state, monkeypatch):
    api = InstantlyApi()
    api.refuse["/campaigns"] = 401
    routed(monkeypatch, api)
    pat = await add_person(state, "pat@example.com")
    campaign = await _draft_campaign(state, [pat])

    await _sender(state, _instantly_config()).run()

    row = one(
        state, "SELECT status, instantly_campaign_id FROM campaigns WHERE id = ?", (campaign.id,)
    )
    assert row["status"] == "draft" and not row["instantly_campaign_id"]
    assert one(state, "SELECT status FROM prospects WHERE id = ?", (pat,))["status"] == "new"


@pytest.mark.asyncio
async def test_approval_mode_deploys_nothing(state, monkeypatch):
    recorder = routed(monkeypatch, InstantlyApi())
    pat = await add_person(state, "pat@example.com")
    campaign = await _draft_campaign(state, [pat])
    config = _instantly_config()
    config.channels.email.require_approval = True

    await _sender(state, config).run()

    assert recorder.requests == []
    assert _campaign_row(state, campaign.id)["status"] == "draft"


# ── The handler's read ──


# A refused or failed read is not an empty inbox: Handler.run() reports an
# incomplete read, so the heartbeat holds sending until replies can be read.
# Its docstring promises True "only if every reply could be fetched".
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer", [401, httpx.Response(200, text="<html>down</html>")], ids=["401", "not_json"]
)
async def test_an_unreadable_instantly_inbox_is_not_a_complete_read(
    state, monkeypatch, waits, answer
):
    from sellbird.agents.handler import Handler

    routed(monkeypatch, answer)
    campaign = await _draft_campaign(state, [])
    await state.update_campaign(campaign.id, instantly_campaign_id="cmp-remote-1", status="active")
    handler = Handler(
        brain=StubBrain(), state=state, config=_instantly_config(), env=channel_env(KEY)
    )

    assert await handler.run() is False
