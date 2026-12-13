"""Stand-ins for the mail and messaging channel tests (tests/test_backend_channels*.py).

A recording HTTP transport, fresh configs (never the shared ``Cfg`` class, whose
attributes other tests change) and fictional people. A test reads what really
landed in the database with tests/helpers/db.py. Nothing here touches the
network, the keychain or the real data folder.
"""

import io
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx

from sellbird.models.prospect import Prospect
from tests.helpers.outbox import now_iso


class Recorder:
    """An ``httpx.MockTransport`` handler: records every request, answers from a script.

    Each answer is an ``httpx.Response``, a status code, a dict or list (sent as a
    200 JSON body), an ``httpx`` exception class (raised as a network failure), or
    a callable taking the request and returning one of those. The last answer
    repeats for every later request."""

    def __init__(self, *answers):
        self.answers = list(answers) or [200]
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if callable(answer) and not isinstance(answer, type):
            answer = answer(request)
        if isinstance(answer, type) and issubclass(answer, httpx.HTTPError):
            raise answer("simulated network failure", request=request)
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, int):
            return httpx.Response(answer)
        return httpx.Response(200, json=answer)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def calls(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests]


def route_httpx(monkeypatch, transport) -> list[dict]:
    """Every ``httpx.AsyncClient`` built during the test goes through ``transport``.

    Returns the keyword arguments each client was built with (timeouts,
    redirects), so a test can check them."""
    real = httpx.AsyncClient
    built: list[dict] = []

    def client(*args, **kwargs):
        built.append(dict(kwargs))
        return real(*args, transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return built


def channel_config(
    *,
    provider="smtp",
    require_approval=True,
    max_daily_sends=50,
    max_bounce_rate=0.05,
    enabled=True,
):
    """A fresh config with what the sender and handler read: one per test."""
    email = SimpleNamespace(
        enabled=enabled,
        provider=provider,
        max_daily_sends=max_daily_sends,
        send_to_risky=False,
        require_approval=require_approval,
        max_bounce_rate=max_bounce_rate,
    )
    return SimpleNamespace(
        persona=SimpleNamespace(
            name="Sam Sender",
            email="sam@sender.example",
            company="Example Outreach",
            role="BD",
            tone="direct",
        ),
        product=SimpleNamespace(
            name="Widget",
            description="d",
            pricing="$",
            key_benefits=["b"],
            objection_responses={},
        ),
        channels=SimpleNamespace(email=email, linkedin=SimpleNamespace(enabled=False)),
    )


def channel_env(instantly_api_key=""):
    return SimpleNamespace(instantly_api_key=instantly_api_key)


async def add_person(
    state,
    email,
    *,
    first="Pat",
    last="Example",
    company="Example Co",
    company_id="",
    status="new",
    email_status="verified",
    phone="",
) -> str:
    """A fictional prospect. Returns their id."""
    return await state.add_prospect(
        Prospect(
            first_name=first,
            last_name=last,
            title="Owner",
            company=company,
            company_id=company_id,
            email=email,
            email_status=email_status,
            email_verified=email_status == "verified",
            status=status,
            phone=phone,
        )
    )


async def queue_email(
    state,
    prospect_id,
    to_email,
    *,
    status="approved",
    step=1,
    campaign_id="c1",
    kind="sequence",
    subject="Widgets for your shop",
    body="A short note about widgets. Would that help?",
    send_at=None,
) -> str:
    item_id = await state.add_outbox_item(
        prospect_id=prospect_id,
        to_email=to_email,
        subject=subject,
        body=body,
        send_at=send_at or now_iso(),
        status=status,
        campaign_id=campaign_id,
        step=step,
        kind=kind,
    )
    assert item_id, "the outbox refused the row"
    return item_id


async def mark_sent(state, item_id, message_id="") -> None:
    await state.update_outbox_item(item_id, status="sent", message_id=message_id, sent_at=now_iso())


class Browser:
    """The user's browser: opens the sign-in page, then comes back to the
    loopback server with the code (or an error)."""

    def __init__(self, query=None):
        self.opened: list[str] = []
        self.query = query
        self.ready = threading.Event()
        self.answers: list[int] = []

    def open(self, url):
        self.opened.append(url)
        self.ready.set()
        return True

    def server(self, handler_class, fail=False):
        browser = self

        class Server:
            def __init__(self, address, handler):
                if fail:
                    raise OSError("no IPv6 loopback")
                self.address = address

            def serve_forever(self):
                if not browser.ready.wait(timeout=5):
                    return
                state = parse_qs(urlparse(browser.opened[0]).query)["state"][0]
                query = browser.query or f"code=the-code&state={state}"
                handler = handler_class.__new__(handler_class)
                handler.path = "/?" + query.replace("{state}", state)
                handler.wfile = io.BytesIO()
                handler.send_response = lambda code, message=None: browser.answers.append(code)
                handler.send_header = lambda *a: None
                handler.end_headers = lambda: None
                handler.do_GET()

            def shutdown(self):
                pass

            def server_close(self):
                pass

        return Server
