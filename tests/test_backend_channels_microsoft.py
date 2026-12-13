"""Microsoft 365 through Graph: token refresh, rate limits and outages, what a
failed send leaves behind, the connection check, and the one-time sign-in.

Graph and the login endpoint are an httpx.MockTransport; the sign-in's
browser and loopback server are stubs. Nothing reaches Microsoft."""

import base64
import hashlib
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from sellbird.integrations import microsoft
from sellbird.integrations.microsoft import GraphError, MicrosoftProvider
from sellbird.state import MAYBE_SENT_PREFIX
from sellbird.workspace_home import Home, use_home
from tests.helpers.backend_channels import (
    Browser,
    add_person,
    channel_config,
    channel_env,
    queue_email,
)
from tests.helpers.db import one

GRAPH_HOST = "graph.microsoft.com"
LOGIN_HOST = "login.microsoftonline.com"


class Tokens:
    def __init__(self, data=None):
        self.data = data if data is not None else {"refresh_token": "rt-1"}
        self.saved: list[dict] = []

    def load(self):
        return self.data

    def save(self, data):
        self.saved.append(data)


class Graph:
    """Graph and the login endpoint. ``script[(method, path suffix)]`` lists
    answers given in turn (the last one repeats) before the defaults."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.script: dict[tuple[str, str], list] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for (method, suffix), answers in self.script.items():
            if request.method == method and request.url.path.endswith(suffix):
                answer = answers.pop(0) if len(answers) > 1 else answers[0]
                if isinstance(answer, type) and issubclass(answer, httpx.HTTPError):
                    raise answer("simulated", request=request)
                return answer if isinstance(answer, httpx.Response) else httpx.Response(answer)
        path = request.url.path
        if request.url.host == LOGIN_HOST:
            return httpx.Response(
                200, json={"access_token": "at-1", "expires_in": 3600, "refresh_token": "rt-2"}
            )
        if path == "/v1.0/me":
            return httpx.Response(200, json={"mail": "Sam@Sender.example"})
        if path == "/v1.0/me/messages" and request.method == "POST":
            return httpx.Response(
                201,
                json={
                    "id": "d1",
                    "internetMessageId": "<d1@sender.example>",
                    "conversationId": "c",
                },
            )
        if path.endswith("/createReply"):
            return httpx.Response(201, json={"id": "r1", "internetMessageId": "<r1@x.example>"})
        if path.endswith("/send"):
            return httpx.Response(202)
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "PATCH":
            return httpx.Response(200, json={})
        if path.endswith("/messages"):
            return httpx.Response(200, json={"value": []})
        return httpx.Response(404, json={"error": {"code": "notFound"}})

    def on(self, method, suffix, *answers):
        self.script[(method, suffix)] = list(answers)

    def calls(self, host=GRAPH_HOST):
        return [(r.method, r.url.path) for r in self.requests if r.url.host == host]


@pytest.fixture
def graph():
    return Graph()


@pytest.fixture
def waits(monkeypatch):
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(microsoft, "asyncio", SimpleNamespace(sleep=sleep))
    return slept


def env(tenant=""):
    return SimpleNamespace(m365_client_id="client-123", m365_tenant_id=tenant)


def provider(graph, tokens=None, config=None) -> MicrosoftProvider:
    return MicrosoftProvider(
        config, env(), httpx.MockTransport(graph), tokens=tokens if tokens else Tokens()
    )


# ── Token refresh ──


@pytest.mark.asyncio
async def test_the_refresh_asks_the_common_tenant_and_is_reused_until_it_expires(graph):
    tokens = Tokens()
    p = provider(graph, tokens)

    assert await p.test_connection() == (True, "Connected as sam@sender.example")
    await p.get_replies()

    [login] = [r for r in graph.requests if r.url.host == LOGIN_HOST]
    assert (login.method, login.url.path) == ("POST", "/organizations/oauth2/v2.0/token")
    form = {k: v[0] for k, v in parse_qs(login.content.decode()).items()}
    assert form == {
        "client_id": "client-123",
        "grant_type": "refresh_token",
        "refresh_token": "rt-1",
        "scope": microsoft.SCOPE,
    }
    graph_calls = [r for r in graph.requests if r.url.host == GRAPH_HOST]
    assert {r.headers["Authorization"] for r in graph_calls} == {"Bearer at-1"}
    assert tokens.saved[0]["refresh_token"] == "rt-2"  # Microsoft rotates it


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401])
async def test_a_rejected_sign_in_fails_the_send_definitely_and_sends_nothing(graph, status):
    graph.on("POST", "/oauth2/v2.0/token", httpx.Response(status, json={"error": "invalid_grant"}))

    result = await provider(graph).send_email("pat@example.com", "Hello", "Hi.")

    assert not result.ok and not result.uncertain
    assert f"token refresh rejected ({status})" in result.error
    assert "Connect this inbox again." in result.error
    assert graph.calls() == []


@pytest.mark.asyncio
async def test_an_unreachable_login_endpoint_is_a_graph_error(graph):
    graph.on("POST", "/oauth2/v2.0/token", httpx.ConnectError)
    with pytest.raises(GraphError, match="token refresh failed"):
        await provider(graph)._token()


@pytest.mark.asyncio
async def test_a_refresh_without_an_access_token_is_refused(graph):
    graph.on("POST", "/oauth2/v2.0/token", httpx.Response(200, json={"expires_in": 3600}))
    with pytest.raises(GraphError, match="no access token"):
        await provider(graph)._token()


# A garbled answer from the token endpoint (not JSON, not an object, an
# expiry that isn't a number) is a failed send that never reached Graph: no
# exception escapes, and the sender never records the row as "may have gone
# out". Gmail guards the same parse (gmail.py, _token).
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>proxy login</html>"),
        httpx.Response(200, json=["not", "an", "object"]),
        httpx.Response(200, json={"access_token": "at-1", "expires_in": "soon"}),
    ],
    ids=["not_json", "a_list", "bad_expiry"],
)
async def test_a_garbled_token_answer_is_a_definite_failure(graph, answer):
    graph.on("POST", "/oauth2/v2.0/token", answer)

    result = await provider(graph).send_email("pat@example.com", "Hello", "Hi.")

    assert not result.ok and not result.uncertain
    assert graph.calls() == []


@pytest.mark.asyncio
async def test_a_garbled_token_answer_is_not_recorded_as_maybe_sent(state, graph):
    from sellbird.agents.sender import Sender

    graph.on("POST", "/oauth2/v2.0/token", httpx.Response(200, text="<html>proxy</html>"))
    pid = await add_person(state, "pat@example.com")
    item = await queue_email(state, pid, "pat@example.com")
    sender = Sender(
        brain=None, state=state, config=channel_config(provider="microsoft"), env=channel_env()
    )
    sender.provider = provider(graph)
    sender.send_pacing = False

    await sender._drain_due()

    row = one(state, "SELECT status, error FROM outbox WHERE id = ?", (item,))
    assert row["status"] == "failed"
    assert not row["error"].startswith(MAYBE_SENT_PREFIX)


def test_a_garbled_token_file_reads_as_not_signed_in(tmp_path):
    home = Home.for_root(tmp_path)
    home.data_dir.mkdir()
    home.m365_token_file.write_text("{not json", encoding="utf-8")
    with use_home(home):
        assert microsoft._load_token() is None
        assert not MicrosoftProvider(None, env()).is_configured()
        microsoft._save_token({"refresh_token": "rt-9"})
        assert microsoft._load_token() == {"refresh_token": "rt-9"}


# ── Rate limits and outages ──


@pytest.mark.asyncio
async def test_a_rate_limit_is_waited_out_once(graph, waits):
    graph.on(
        "GET",
        "/v1.0/me",
        httpx.Response(429, headers={"Retry-After": "3"}),
        httpx.Response(200, json={"mail": "sam@sender.example"}),
    )

    assert await provider(graph)._my_address() == "sam@sender.example"
    assert waits == [3.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "retry_after,slept,calls", [("soon", [5.0], 2), ("60", [], 1)], ids=["unreadable", "too_long"]
)
async def test_retry_after_is_read_carefully(graph, waits, retry_after, slept, calls):
    graph.on("GET", "/v1.0/me", httpx.Response(503, headers={"Retry-After": retry_after}))

    with pytest.raises(GraphError) as info:
        await provider(graph)._my_address()

    assert info.value.uncertain and waits == slept
    assert graph.calls().count(("GET", "/v1.0/me")) == calls


@pytest.mark.asyncio
async def test_a_rate_limited_send_is_retried_because_it_never_happened(graph, waits):
    graph.on("POST", "/send", httpx.Response(429, headers={"Retry-After": "1"}), 202)

    result = await provider(graph).send_email("pat@example.com", "Hello", "Hi.")

    assert result.ok and result.message_id == "<d1@sender.example>"
    assert graph.calls().count(("POST", "/v1.0/me/messages/d1/send")) == 2


@pytest.mark.asyncio
async def test_a_503_on_the_send_is_never_repeated(graph, waits):
    graph.on("POST", "/send", httpx.Response(503, headers={"Retry-After": "1"}))

    result = await provider(graph).send_email("pat@example.com", "Hello", "Hi.")

    assert not result.ok and result.uncertain and waits == []
    assert graph.calls().count(("POST", "/v1.0/me/messages/d1/send")) == 1
    assert ("DELETE", "/v1.0/me/messages/d1") not in graph.calls()  # kept to check


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,uncertain",
    [(httpx.ConnectError, False), (httpx.ConnectTimeout, False), (httpx.ReadTimeout, True)],
)
async def test_a_network_failure_on_the_send_says_whether_it_may_have_left(
    graph, failure, uncertain
):
    graph.on("POST", "/send", failure)

    result = await provider(graph).send_email("pat@example.com", "Hello", "Hi.")

    assert not result.ok and result.uncertain is uncertain
    # A draft is deleted only when the message certainly didn't go.
    assert (("DELETE", "/v1.0/me/messages/d1") in graph.calls()) is not uncertain


@pytest.mark.asyncio
async def test_an_expired_token_on_graph_is_a_definite_failure(graph):
    graph.on("POST", "/v1.0/me/messages", httpx.Response(401, json={"error": "expired"}))
    result = await provider(graph).send_email("pat@example.com", "Hello", "Hi.")
    assert not result.ok and not result.uncertain and "Graph 401" in result.error


@pytest.mark.asyncio
async def test_a_draft_that_cannot_be_deleted_does_not_hide_the_failure(graph):
    graph.on("POST", "/send", httpx.Response(400, json={"error": "bad"}))
    graph.on("DELETE", "/v1.0/me/messages/d1", httpx.Response(500))

    result = await provider(graph).send_email("pat@example.com", "Hello", "Hi.")

    assert not result.ok and not result.uncertain and "Graph 400" in result.error


@pytest.mark.asyncio
async def test_a_reply_whose_update_fails_goes_out_unthreaded(graph):
    graph.on("PATCH", "/v1.0/me/messages/r1", httpx.Response(400))

    result = await provider(graph).send_email(
        "pat@example.com", "Re: Hello", "Tuesday works.", thread_ref="their-message"
    )

    assert result.ok and result.message_id == "<d1@sender.example>"
    assert graph.calls() == [
        ("GET", "/v1.0/me"),
        ("POST", "/v1.0/me/messages/their-message/createReply"),
        ("PATCH", "/v1.0/me/messages/r1"),
        ("DELETE", "/v1.0/me/messages/r1"),
        ("POST", "/v1.0/me/messages"),
        ("POST", "/v1.0/me/messages/d1/send"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer,message",
    [
        (httpx.Response(200, content=b""), "empty response"),
        (httpx.Response(200, text="<html/>"), "malformed JSON"),
        (httpx.Response(200, json=[1]), "expected a JSON object"),
    ],
)
async def test_an_unreadable_graph_answer_is_a_graph_error(graph, answer, message):
    graph.on("GET", "/v1.0/me", answer)
    with pytest.raises(GraphError, match=message):
        await provider(graph)._my_address()


# ── The connection check ──


@pytest.mark.asyncio
async def test_the_connection_check_names_what_is_missing(graph):
    no_id = MicrosoftProvider(None, SimpleNamespace(), httpx.MockTransport(graph), tokens=Tokens())
    assert await no_id.test_connection() == (False, "M365_CLIENT_ID missing from .env")

    unsigned = MicrosoftProvider(None, env(), httpx.MockTransport(graph), tokens=Tokens({}))
    ok, detail = await unsigned.test_connection()
    assert not ok and detail

    graph.on("GET", "/mailFolders/inbox/messages", httpx.Response(403, json={"error": "denied"}))
    ok, detail = await provider(graph).test_connection()
    assert not ok and "Graph 403" in detail
    [probe] = [r for r in graph.requests if r.url.path.endswith("/inbox/messages")]
    assert dict(probe.url.params) == {"$top": "1", "$select": "id"}


@pytest.mark.parametrize(
    "link",
    [
        "https://graph.microsoft.com:99999/v1.0/me/mailFolders/inbox/messages",
        "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages#frag",
        "http://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages",
        "https://graph.example.com/v1.0/me/mailFolders/inbox/messages",
        None,
    ],
)
def test_a_next_link_that_points_anywhere_else_is_refused(link):
    with pytest.raises(GraphError):
        microsoft._checked_next_link(link)


def test_the_signed_in_address_comes_from_graph():
    seen = []

    def answer(request):
        seen.append(request)
        return httpx.Response(200, json={"mail": None, "userPrincipalName": " Sam@Sender.example "})

    assert microsoft.authorized_address("at-1", httpx.MockTransport(answer)) == "sam@sender.example"
    assert seen[0].headers["Authorization"] == "Bearer at-1"
    assert dict(seen[0].url.params) == {"$select": "mail,userPrincipalName"}
    with pytest.raises(httpx.HTTPStatusError):
        microsoft.authorized_address("bad", httpx.MockTransport(lambda r: httpx.Response(401)))


# ── The one-time sign-in ──


def sign_in(monkeypatch, browser: Browser, token_answer, **kwargs):
    posts = []

    def post(url, data=None, timeout=None):
        posts.append({"url": url, "data": data, "timeout": timeout})
        return token_answer

    monkeypatch.setattr(microsoft.webbrowser, "open", browser.open)
    monkeypatch.setattr(microsoft.httpx, "post", post)

    def server(address, handler):
        return browser.server(handler)(address, handler)

    def server_v6(address, handler):
        return browser.server(handler, fail=True)(address, handler)

    monkeypatch.setattr(microsoft, "_LoopbackServer", server)
    monkeypatch.setattr(microsoft, "_LoopbackServerV6", server_v6)
    saved: list[dict] = []
    ok = microsoft.run_auth_flow("client-123", save=saved.append, **kwargs)
    return ok, posts, saved


def test_a_sign_in_exchanges_the_code_with_pkce_and_saves_the_refresh_token(monkeypatch):
    browser = Browser()
    answer = httpx.Response(
        200, json={"refresh_token": "rt-new", "access_token": "at-new", "scope": "Mail.Send"}
    )

    ok, posts, saved = sign_in(monkeypatch, browser, answer, tenant="tenant-abc")

    assert ok and browser.answers == [200]
    opened = parse_qs(urlparse(browser.opened[0]).query)
    assert urlparse(browser.opened[0]).path == "/tenant-abc/oauth2/v2.0/authorize"
    assert opened["code_challenge_method"] == ["S256"] and opened["prompt"] == ["select_account"]
    assert opened["redirect_uri"] == [f"http://localhost:{microsoft.LOOPBACK_PORT}"]
    [post] = posts
    assert post["url"] == "https://login.microsoftonline.com/tenant-abc/oauth2/v2.0/token"
    assert post["data"]["grant_type"] == "authorization_code"
    assert post["data"]["code"] == "the-code"
    digest = hashlib.sha256(post["data"]["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == opened["code_challenge"][0]
    assert saved[0]["refresh_token"] == "rt-new" and saved[0]["tenant"] == "tenant-abc"
    assert saved[0]["scope"] == "Mail.Send"


@pytest.mark.parametrize(
    "query,token_answer",
    [
        ("error=access_denied&error_description=User+said+no&state={state}", None),
        (None, httpx.Response(400, text="invalid_grant")),
        (None, httpx.Response(200, json={"access_token": "at-new"})),
    ],
    ids=["refused_in_browser", "exchange_refused", "no_refresh_token"],
)
def test_a_sign_in_that_goes_wrong_saves_nothing(monkeypatch, query, token_answer):
    ok, posts, saved = sign_in(monkeypatch, Browser(query), token_answer)
    assert ok is False and saved == []
    if query:
        assert posts == []  # nothing to exchange


def test_a_sign_in_as_another_account_saves_nothing(monkeypatch):
    monkeypatch.setattr(
        microsoft, "authorized_address", lambda token, transport=None: "admin@x.example"
    )
    answer = httpx.Response(200, json={"refresh_token": "rt-new", "access_token": "at-new"})
    ok, _, saved = sign_in(monkeypatch, Browser(), answer, expected_address="sam@sender.example")
    assert ok is False and saved == []


def test_no_client_id_opens_nothing(monkeypatch):
    browser = Browser()
    monkeypatch.setattr(microsoft.webbrowser, "open", browser.open)
    assert microsoft.run_auth_flow("") is False and browser.opened == []


def test_a_signed_in_record_is_json(tmp_path):
    home = Home.for_root(tmp_path)
    with use_home(home):
        microsoft._save_token({"refresh_token": "rt-1", "tenant": "organizations"})
    assert json.loads(home.m365_token_file.read_text(encoding="utf-8"))["tenant"] == "organizations"
