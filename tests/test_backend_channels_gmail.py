"""Gmail: the token refresh, the send request, the connection check, the
token file and the one-time sign-in.

Google is an httpx.MockTransport; the sign-in's browser and loopback server
are stubs (tests.helpers.backend_channels.Browser). Nothing reaches Google."""

import base64
import email
import email.policy
import http.server
import json
import os
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from sellbird.integrations import gmail
from sellbird.integrations.gmail import GmailError, GmailProvider
from sellbird.integrations.mail_provider import MailIdentity
from sellbird.workspace_home import Home, use_home
from tests.helpers.backend_channels import Browser
from tests.helpers.gmail import Tokens
from tests.helpers.system import record_chmod

API = "/gmail/v1/users/me"


class Google:
    """The token endpoint and the Gmail API, with overrides by path suffix."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.override: dict[str, object] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for suffix, answer in self.override.items():
            if request.url.path.endswith(suffix):
                if isinstance(answer, type) and issubclass(answer, httpx.HTTPError):
                    raise answer("simulated", request=request)
                assert isinstance(answer, httpx.Response)
                return answer
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "at-1", "expires_in": 3599})
        if request.url.path == API + "/messages/send":
            return httpx.Response(200, json={"id": "g1", "threadId": "t1"})
        if request.url.path == API + "/messages/g1":
            headers = [{"name": "Message-ID", "value": "<abc@mail.example.com>"}]
            return httpx.Response(200, json={"payload": {"headers": headers}})
        if request.url.path == API + "/profile":
            return httpx.Response(200, json={"emailAddress": "dana@example.com"})
        return httpx.Response(404)

    def api_calls(self):
        return [
            (r.method, r.url.path) for r in self.requests if r.url.host == "gmail.googleapis.com"
        ]


def env(client_id="id-123", client_secret="secret-456"):
    return SimpleNamespace(gmail_client_id=client_id, gmail_client_secret=client_secret)


def provider(google, tokens=None, **kw) -> GmailProvider:
    return GmailProvider(
        SimpleNamespace(),
        kw.pop("env", env()),
        httpx.MockTransport(google),
        identity=MailIdentity("dana@example.com", "Dana Example"),
        tokens=tokens if tokens is not None else Tokens({"refresh_token": "rt-1"}),
    )


# ── Token refresh ──


@pytest.mark.asyncio
async def test_the_refresh_request_and_its_token_is_reused():
    google = Google()
    p = provider(google)

    assert (await p.test_connection()) == (True, "Connected as dana@example.com")
    await p.test_connection()

    [refresh] = [r for r in google.requests if r.url.host == "oauth2.googleapis.com"]
    assert (refresh.method, refresh.url.path) == ("POST", "/token")
    assert {k: v[0] for k, v in parse_qs(refresh.content.decode()).items()} == {
        "client_id": "id-123",
        "client_secret": "secret-456",
        "refresh_token": "rt-1",
        "grant_type": "refresh_token",
    }
    profile = [r for r in google.requests if r.url.path == API + "/profile"]
    assert len(profile) == 2 and {r.headers["Authorization"] for r in profile} == {"Bearer at-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403])
async def test_a_rejected_sign_in_sends_nothing_and_says_how_to_fix_it(status):
    google = Google()
    google.override["/token"] = httpx.Response(status, json={"error": "invalid_grant"})
    p = provider(google)

    result = await p.send_email("pat@example.com", "Hello", "Hi.")

    assert not result.ok and not result.uncertain
    assert google.api_calls() == []
    assert p._token_problem == (
        f"Google rejected the saved Gmail sign-in ({status}). Connect this inbox again."
    )
    with pytest.raises(GmailError, match="Google rejected the saved Gmail sign-in"):
        await p.get_replies()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer,why",
    [
        (httpx.Response(503), "(HTTP 503)"),
        (httpx.Response(429), "(HTTP 429)"),
        (httpx.ConnectError, "(ConnectError)"),
        (httpx.ReadTimeout, "(ReadTimeout)"),
    ],
    ids=["503", "429", "connect_error", "timeout"],
)
async def test_an_unreachable_google_is_tried_again_next_cycle(answer, why):
    google = Google()
    google.override["/token"] = answer
    p = provider(google)

    assert await p._token() is None
    assert p._token_problem == (
        f"couldn't reach Google to refresh the Gmail sign-in {why}; "
        "Sellbird tries again next cycle."
    )
    result = await p.send_email("pat@example.com", "Hello", "Hi.")
    assert not result.ok and google.api_calls() == []


@pytest.mark.asyncio
async def test_the_main_mailbox_points_at_the_auth_command():
    google = Google()
    google.override["/token"] = httpx.Response(401)
    p = GmailProvider(SimpleNamespace(), env(), httpx.MockTransport(google))
    p._load = lambda: {"refresh_token": "rt-1"}

    assert await p._token() is None
    assert p._token_problem.endswith("Run 'sellbird gmail auth'.")


# ── The send ──


@pytest.mark.asyncio
async def test_a_threaded_reply_is_one_raw_mime_post_then_a_message_id_lookup():
    google = Google()

    result = await provider(google).send_email(
        "pat@example.com",
        "Re: Hello",
        "Tuesday works.",
        thread_ref="t1",
        in_reply_to="<their@example.com>",
        headers=[("List-Unsubscribe", "<mailto:dana@example.com>")],
    )

    assert google.api_calls() == [("POST", API + "/messages/send"), ("GET", API + "/messages/g1")]
    send, meta = [r for r in google.requests if r.url.host == "gmail.googleapis.com"]
    payload = json.loads(send.content)
    assert set(payload) == {"raw", "threadId"} and payload["threadId"] == "t1"
    mime = email.message_from_bytes(
        base64.urlsafe_b64decode(payload["raw"]), policy=email.policy.default
    )
    assert mime["To"] == "pat@example.com"
    assert mime["From"] == "Dana Example <dana@example.com>"
    assert mime["Subject"] == "Re: Hello"
    assert mime["In-Reply-To"] == mime["References"] == "<their@example.com>"
    assert mime["List-Unsubscribe"] == "<mailto:dana@example.com>"
    assert mime.get_content().strip() == "Tuesday works."
    assert dict(meta.url.params) == {"format": "metadata", "metadataHeaders": "Message-ID"}
    # Bounces are matched on the RFC Message-ID, replies threaded on Gmail's thread.
    assert (result.ok, result.message_id, result.thread_ref) == (
        True,
        "<abc@mail.example.com>",
        "t1",
    )


@pytest.mark.asyncio
async def test_a_send_without_a_metadata_answer_falls_back_to_the_gmail_id():
    google = Google()
    google.override["/messages/g1"] = httpx.Response(500)
    result = await provider(google).send_email("pat@example.com", "Hello", "Hi.")
    assert result.ok and result.message_id == "g1"


# ── The connection check, the token file ──


@pytest.mark.asyncio
async def test_the_connection_check_names_what_is_missing():
    google = Google()
    assert await provider(google, env=env(client_secret="")).test_connection() == (
        False,
        "GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET missing from .env",
    )
    ok, detail = await provider(google, tokens=Tokens(None)).test_connection()
    assert not ok and detail
    google.override["/profile"] = httpx.Response(403)
    assert await provider(google).test_connection() == (
        False,
        "Token refresh or profile fetch failed",
    )
    assert google.api_calls() == [("GET", API + "/profile")]


def test_the_signed_in_address_comes_from_the_profile():
    seen = []

    def answer(request):
        seen.append(request)
        return httpx.Response(200, json={"emailAddress": " Dana@Example.com "})

    assert gmail.authorized_address("at-1", httpx.MockTransport(answer)) == "dana@example.com"
    assert seen[0].url.path == API + "/profile"
    assert seen[0].headers["Authorization"] == "Bearer at-1"
    with pytest.raises(httpx.HTTPStatusError):
        gmail.authorized_address("bad", httpx.MockTransport(lambda r: httpx.Response(401)))


def test_the_token_file_is_private_and_a_garbled_one_is_no_sign_in(tmp_path, monkeypatch):
    home = Home.for_root(tmp_path)
    modes = record_chmod(monkeypatch)
    with use_home(home):
        assert gmail._load_token() is None  # no file yet
        gmail._save_token({"refresh_token": "rt-9", "scope": gmail.SCOPE})
        assert gmail._load_token()["refresh_token"] == "rt-9"
        # Asked for owner-only on every OS; really 0600 where the file system keeps modes.
        assert modes == [(os.fspath(home.gmail_token_file), 0o600)]
        if os.name == "posix":
            assert home.gmail_token_file.stat().st_mode & 0o777 == 0o600
        home.gmail_token_file.write_text("{garbled", encoding="utf-8")
        assert gmail._load_token() is None
        home.gmail_token_file.write_text('{"scope": "x"}', encoding="utf-8")
        assert gmail._load_token() is None  # no refresh token in it


# ── The one-time sign-in ──


def sign_in(monkeypatch, browser: Browser, token_answer, client_secret="secret-456", **kwargs):
    posts = []

    def post(url, data=None, timeout=None):
        posts.append({"url": url, "data": data, "timeout": timeout})
        return token_answer

    def server(address, handler):
        return browser.server(handler)(address, handler)

    monkeypatch.setattr(gmail.webbrowser, "open", browser.open)
    monkeypatch.setattr(gmail.httpx, "post", post)
    monkeypatch.setattr(http.server, "HTTPServer", server)
    saved: list[dict] = []
    ok = gmail.run_auth_flow("id-123", client_secret, save=saved.append, **kwargs)
    return ok, posts, saved


def test_a_sign_in_asks_for_offline_access_and_saves_the_refresh_token(monkeypatch):
    browser = Browser()
    answer = httpx.Response(200, json={"refresh_token": "rt-new", "access_token": "at-new"})

    ok, posts, saved = sign_in(monkeypatch, browser, answer)

    assert ok and browser.answers == [200]
    asked = parse_qs(urlparse(browser.opened[0]).query)
    assert browser.opened[0].startswith(gmail.AUTH_URL + "?")
    assert asked["access_type"] == ["offline"] and asked["prompt"] == ["consent"]
    assert asked["scope"] == [gmail.SCOPE]
    assert asked["redirect_uri"] == [f"http://localhost:{gmail.LOOPBACK_PORT}"]
    [post] = posts
    assert post["url"] == gmail.TOKEN_URL and post["timeout"] == 30
    assert post["data"] == {
        "client_id": "id-123",
        "client_secret": "secret-456",
        "code": "the-code",
        "grant_type": "authorization_code",
        "redirect_uri": f"http://localhost:{gmail.LOOPBACK_PORT}",
    }
    assert saved[0]["refresh_token"] == "rt-new" and saved[0]["scope"] == gmail.SCOPE


@pytest.mark.parametrize(
    "query,token_answer",
    [
        ("error=access_denied&state={state}", None),
        (None, httpx.Response(400, text="invalid_grant")),
        (None, httpx.Response(200, json={"access_token": "at-new"})),
    ],
    ids=["refused_in_browser", "exchange_refused", "no_refresh_token"],
)
def test_a_sign_in_that_goes_wrong_saves_nothing(monkeypatch, query, token_answer):
    ok, posts, saved = sign_in(monkeypatch, Browser(query), token_answer)
    assert ok is False and saved == []
    assert (posts == []) is bool(query)


def test_a_sign_in_as_another_account_saves_nothing(monkeypatch):
    monkeypatch.setattr(
        gmail, "authorized_address", lambda token, transport=None: "someone@example.net"
    )
    answer = httpx.Response(200, json={"refresh_token": "rt-new", "access_token": "at-new"})
    ok, _, saved = sign_in(monkeypatch, Browser(), answer, expected_address="dana@example.com")
    assert ok is False and saved == []


def test_no_client_secret_opens_nothing(monkeypatch):
    browser = Browser()
    monkeypatch.setattr(gmail.webbrowser, "open", browser.open)
    assert gmail.run_auth_flow("id-123", "") is False and browser.opened == []
