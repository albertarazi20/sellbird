"""The other outside services: Precleared (the cold-email check), TrulyInbox
(warmup), the Claude usage gauge, and the email signature's image reading.
Each test checks the request built, what each kind of answer becomes, and
what is stored, read back with SQL.

Nothing here reaches the network, the keychain or the home folder: HTTP
answers from httpx.MockTransport, the home folder and the config folder are
moved into tmp_path, and the keychain command is a stand-in. Every key,
address and name is made up."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from sellbird.integrations import precleared as pc
from sellbird.integrations import quota
from sellbird.integrations import signature as sig
from sellbird.integrations import trulyinbox as ti
from tests.helpers.backend_services import Web, json_response, patch_http
from tests.helpers.db import setting
from tests.helpers.precleared import CONSENT_BODY, OK_BODY

PC_KEY = "pc-test-key-0007"
TI_KEY = "ti-test-key-0008"
TOKEN = "oauth-test-token-0009"
LEAD = "pat@example.com"
MAILBOX = "sales@example.com"


def _now():
    return datetime.now(UTC)


# ── Precleared: the request and the stored verdict ──


def _precleared(answer, **kwargs):
    web = Web(answer if callable(answer) else (lambda request: answer))
    client = pc.PreclearedClient(sender_country="GB", transport=httpx.MockTransport(web), **kwargs)
    return client, web


@pytest.mark.asyncio
async def test_a_check_sends_the_key_only_as_a_bearer_header_and_stores_the_verdict(state):
    client, web = _precleared(
        lambda request: json_response(OK_BODY),
        api_key=PC_KEY,
        pitch="Roof inspections",
        prospect_country="gb",
    )
    await state.set_setting(pc.UNKNOWN_PREFIX + LEAD, '{"attempts": 2}')
    result = await client.check(" Pat@Example.com ", state, company="Sample Roofing Co")
    assert result.allowed and result.verdict == "ok_to_email"
    (request,) = web.requests
    assert (request.method, str(request.url)) == ("POST", pc.API_URL)
    assert request.headers["authorization"] == f"Bearer {PC_KEY}"
    assert request.headers["user-agent"] == pc.USER_AGENT
    body = json.loads(request.content)
    assert body == {
        "recipient_email": LEAD,
        "sender_country": "GB",
        "address_source": "unknown",
        "existing_customer": False,
        "pitch": "Roof inspections",
        "default_recipient_country": "GB",
        "company_name": "Sample Roofing Co",
    }
    assert PC_KEY not in str(request.url) and PC_KEY not in request.content.decode()
    stored = json.loads(setting(state.db_path, pc.SETTINGS_PREFIX + LEAD))
    assert (stored["verdict"], stored["receipt_id"]) == ("ok_to_email", "cc_rcpt_OK0000000001")
    assert stored["inputs"] == client._fingerprint("", "Sample Roofing Co", "")
    assert setting(state.db_path, pc.UNKNOWN_PREFIX + LEAD) is None


@pytest.mark.parametrize(
    ("stored", "asks"),
    [
        ("{not json", True),
        (lambda c: {"verdict": "ok_to_email", "inputs": c._fingerprint()}, True),  # no date
        (
            lambda c: {
                "verdict": "consent_needed",
                "inputs": c._fingerprint(),
                "checked_at": (_now() - timedelta(days=31)).isoformat(),
            },
            True,
        ),
        (
            lambda c: {
                "verdict": "consent_needed",
                "inputs": c._fingerprint(),
                "checked_at": _now().replace(tzinfo=None).isoformat(),  # naive: read as UTC
            },
            False,
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_stored_verdict_is_used_only_while_it_is_good(state, stored, asks):
    client, web = _precleared(lambda request: json_response(CONSENT_BODY))
    raw = stored if isinstance(stored, str) else json.dumps(stored(client))
    await state.set_setting(pc.SETTINGS_PREFIX + LEAD, raw)
    result = await client.clear(LEAD, state)
    assert result.verdict == "consent_needed" and not result.allowed
    assert (len(web.requests) == 1) is asks
    assert result.cached is (not asks)


@pytest.mark.parametrize(
    ("at", "attempts", "expected"),
    [
        ("not a time", 2, 1),  # an unreadable count starts again
        (lambda: _now().replace(tzinfo=None).isoformat(), 1, 2),  # naive and recent: counts on
        (lambda: (_now() - timedelta(days=40)).replace(tzinfo=None).isoformat(), 2, 1),
    ],
)
@pytest.mark.asyncio
async def test_unknown_answers_are_counted_per_address_and_facts(state, at, attempts, expected):
    client, _ = _precleared(lambda request: json_response({"verdict": "unknown"}))
    when = at() if callable(at) else at
    await state.set_setting(
        pc.UNKNOWN_PREFIX + LEAD,
        json.dumps({"inputs": client._fingerprint(), "attempts": attempts, "at": when}),
    )
    result = await client.check(LEAD, state)
    assert result.unknown_attempts == expected
    stored = json.loads(setting(state.db_path, pc.UNKNOWN_PREFIX + LEAD))
    assert stored["attempts"] == expected and stored["inputs"] == client._fingerprint()
    assert setting(state.db_path, pc.SETTINGS_PREFIX + LEAD) is None  # unknown is never cached


@pytest.mark.parametrize(
    "buy_url",
    [
        "https://[2001:db8::1]/buy",  # an address, not Precleared or its checkout
        "https://[2001:db8::1]evil/buy",  # a malformed authority after the brackets
        "https://checkout.stripe.com.evil.example/pay",
        "https://precleared.dev.evil.example/buy",
    ],
)
@pytest.mark.asyncio
async def test_a_checkout_link_elsewhere_falls_back_to_the_buy_page(state, buy_url):
    client, _ = _precleared(
        lambda request: json_response({"buy_url": buy_url}, status=402), api_key=PC_KEY
    )
    result = await client.check(LEAD, state)
    assert (result.hold_kind, result.fix_url) == ("out_of_checks", pc.BUY_URL)


@pytest.mark.asyncio
async def test_a_hold_is_stored_and_a_naive_time_is_read_as_utc(state):
    held = pc.Clearance(allowed=False, held=True, hold_kind="rate_limited", reason="Slow down")
    await pc.record_hold(state, held, waiting=0)
    stored = json.loads(setting(state.db_path, pc.STATUS_KEY))
    assert (stored["status"], stored["kind"], stored["waiting"]) == ("held", "rate_limited", 1)
    naive = _now().replace(tzinfo=None, microsecond=0).isoformat()
    await state.set_setting(pc.STATUS_KEY, json.dumps({**stored, "at": naive}))
    assert (await pc.current_hold(state))["kind"] == "rate_limited"
    await pc.clear_hold(state)
    assert setting(state.db_path, pc.STATUS_KEY) == ""
    # A damaged row is no hold, not a crash.
    for damaged in ("{bad", "[1, 2]"):
        await state.set_setting(pc.STATUS_KEY, damaged)
        assert await pc.current_hold(state) == {}


@pytest.mark.asyncio
async def test_a_database_that_fails_never_stops_a_cycle_over_a_hold(caplog):
    class Broken:
        async def get_setting(self, *a, **kw):
            raise RuntimeError("database is locked")

        async def set_setting(self, *a, **kw):
            raise RuntimeError("database is locked")

    held = pc.Clearance(allowed=False, held=True, hold_kind="unavailable")
    await pc.record_hold(Broken(), held, waiting=3)
    await pc.clear_hold(Broken())
    assert "failed to record the hold" in caplog.text
    assert "failed to clear the hold" in caplog.text


# ── TrulyInbox ──


@pytest.fixture(autouse=True)
def _no_rejected_keys():
    ti._REJECTED.clear()
    yield
    ti._REJECTED.clear()


def _ok(data):
    return httpx.Response(200, json={"success": True, "data": data})


def _trulyinbox(warmup=None, stats=None, accounts=None):
    def handler(request):
        path = request.url.path
        if path == "/v2/workspaces":
            return _ok([{"id": "not-a-number"}, {"id": 42}])
        if path == "/v2/workspaces/42/accounts":
            return _ok(accounts if accounts is not None else [{"id": 7, "emailAddress": MAILBOX}])
        if path == "/v2/workspaces/42/accounts/7/warmup":
            return _ok(warmup or {"warmupStatus": "active", "warmupStartDate": "2026-11-01"})
        if path == "/v2/workspaces/42/accounts/7/analytics/stats":
            if isinstance(stats, str):
                return httpx.Response(200, text=stats)
            return _ok(stats or {"dailyBreakdown": [{"sent": 40, "spamDetected": 1}]})
        raise AssertionError(f"unexpected request to {path}")

    return Web(handler)


@pytest.mark.asyncio
async def test_trulyinbox_requests_are_reads_with_the_key_in_one_header():
    web = _trulyinbox()
    health = await ti.TrulyInbox(TI_KEY, transport=httpx.MockTransport(web)).mailbox_health(
        f"  {MAILBOX} "
    )
    assert (health.found, health.warming, health.sent, health.spam) == (True, True, 40, 1)
    assert [r.url.path for r in web.requests] == [
        "/v2/workspaces",
        "/v2/workspaces/42/accounts",
        "/v2/workspaces/42/accounts/7/warmup",
        "/v2/workspaces/42/accounts/7/analytics/stats",
    ]
    assert all(r.method == "GET" and r.url.host == "lynx-api.trulyinbox.com" for r in web.requests)
    assert all(r.headers["authorization"] == f"Bearer {TI_KEY}" for r in web.requests)
    assert all(TI_KEY not in str(r.url) for r in web.requests)
    assert dict(web.requests[1].url.params) == {"q": MAILBOX, "limit": str(ti.FIND_LIMIT)}
    assert dict(web.requests[3].url.params) == {"days": str(ti.REPORT_DAYS)}


@pytest.mark.asyncio
async def test_trulyinbox_odd_numbers_and_dates_are_read_safely():
    web = _trulyinbox(
        warmup={"warmupStatus": "warming", "warmupStartDate": "the first of the month"},
        # Python reads NaN and Infinity in JSON, so a server may send them.
        stats='{"success": true, "data": {"dailyBreakdown": ['
        '{"sent": 12.9, "spamDetected": 1.5}, {"sent": NaN, "spamDetected": -3}, '
        '{"sent": true, "spamDetected": null}], "deliverabilityRate": Infinity}}',
    )
    health = await ti.TrulyInbox(TI_KEY, "42", transport=httpx.MockTransport(web)).mailbox_health(
        MAILBOX
    )
    assert (health.sent, health.spam, health.started_on, health.score) == (12, 1, None, None)


@pytest.mark.parametrize(
    "warmup",
    [
        {"warmupStatus": "active", "accountState": "AUTH_EXPIRED"},
        {"warmupStatus": "active", "sendCheckFailed": True},
        {"warmupStatus": "active", "statusBucket": "disconnected"},
    ],
)
@pytest.mark.asyncio
async def test_a_mailbox_trulyinbox_cannot_sign_in_to_is_not_warming(warmup):
    web = _trulyinbox(warmup=warmup)
    health = await ti.TrulyInbox(TI_KEY, "42", transport=httpx.MockTransport(web)).mailbox_health(
        MAILBOX
    )
    assert (health.login_ok, health.warming) == (False, False)


@pytest.mark.asyncio
async def test_an_account_id_that_is_not_a_number_is_never_put_in_a_path():
    web = _trulyinbox(accounts=[{"id": "7/../../admin", "emailAddress": MAILBOX}])
    health = await ti.TrulyInbox(TI_KEY, "42", transport=httpx.MockTransport(web)).mailbox_health(
        MAILBOX
    )
    assert not health.found and len(web.requests) == 1


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(403, json={"errorCode": "150004"}), ti.WRONG_WORKSPACE),
        (httpx.Response(403, json={"error": {"code": "Api.ScopeForbidden"}}), ti.MISSING_SCOPE),
        (httpx.Response(403, json={"errorCode": 40006}), ti.PAUSED),  # zeros dropped
        (httpx.Response(429, text=""), ti.RATE_LIMITED),
        (httpx.Response(200, text="<html>maintenance</html>"), ti.UNREADABLE),
        (httpx.Response(200, json={"success": False}), "TrulyInbox returned 200."),
        (httpx.Response(418, json={"errorMessage": f"teapot {TI_KEY}"}), "teapot [hidden]"),
    ],
)
@pytest.mark.asyncio
async def test_trulyinbox_errors_say_what_to_do(response, message):
    client = ti.TrulyInbox(TI_KEY, "42", transport=httpx.MockTransport(lambda r: response))
    with pytest.raises(ti.TrulyInboxError) as raised:
        await client.mailbox_health(MAILBOX)
    assert message in str(raised.value) and TI_KEY not in str(raised.value)


@pytest.mark.asyncio
async def test_a_lockout_is_not_remembered_as_a_bad_key():
    calls = []

    def locked(request):
        calls.append(request)
        return httpx.Response(401, json={"errorCode": "150006"})

    for _ in range(2):
        with pytest.raises(ti.TrulyInboxError, match="locked this computer out"):
            await ti.TrulyInbox(TI_KEY, "42", transport=httpx.MockTransport(locked)).mailbox_health(
                MAILBOX
            )
    assert len(calls) == 2  # the key was not latched as rejected


@pytest.mark.asyncio
async def test_no_workspace_with_a_number_is_said_so():
    web = Web(lambda request: _ok([{"id": "abc"}, "junk"]))
    with pytest.raises(ti.TrulyInboxError, match="Couldn't find the TrulyInbox workspace"):
        await ti.TrulyInbox(TI_KEY, transport=httpx.MockTransport(web)).mailbox_health(MAILBOX)


@pytest.mark.asyncio
async def test_current_health_reads_the_key_from_the_environment(monkeypatch):
    monkeypatch.delenv("TRULYINBOX_API_KEY", raising=False)
    monkeypatch.delenv("TRULYINBOX_WORKSPACE_ID", raising=False)
    assert await ti.current_health(MAILBOX) == (None, "")
    monkeypatch.setenv("TRULYINBOX_API_KEY", f" {TI_KEY} ")
    monkeypatch.setenv("TRULYINBOX_WORKSPACE_ID", "42")
    web = patch_http(monkeypatch, ti, _trulyinbox())
    health, error = await ti.current_health(MAILBOX)
    assert health.found and error == ""
    assert web.client_kwargs[0]["timeout"] == ti.TIMEOUT
    assert web.requests[0].url.path == "/v2/workspaces/42/accounts"  # no lookup with an id set
    monkeypatch.setenv("TRULYINBOX_WORKSPACE_ID", "workspace-one")
    assert await ti.current_health(MAILBOX) == (None, ti.BAD_WORKSPACE_ID)


@pytest.mark.asyncio
async def test_the_warmup_choice_is_stored_and_a_damaged_one_is_no_choice(state):
    await ti.set_choice(state, "connected")
    stored = json.loads(setting(state.db_path, ti.CHOICE_KEY))
    assert stored["choice"] == "connected" and datetime.fromisoformat(stored["at"])
    await state.set_setting(ti.CHOICE_KEY, "{damaged")
    assert await ti.get_choice(state) == ""
    await state.set_setting(ti.CHOICE_KEY, json.dumps({"choice": "something else"}))
    assert await ti.get_choice(state) == ""


# ── The Claude usage gauge: where the token comes from ──


def _credentials(folder, token: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    blob = {"claudeAiOauth": {"accessToken": token, "refreshToken": "r"}}
    (folder / ".credentials.json").write_text(json.dumps(blob))


class Keychain:
    """The macOS `security` command, answering from a table."""

    def __init__(self, items=None, dump="", error=None):
        self.items = items or {}
        self.dump = dump
        self.error = error
        self.calls: list[list[str]] = []

    def run(self, args, **kwargs):
        self.calls.append(list(args))
        if self.error is not None:
            raise self.error
        if args[1] == "dump-keychain":
            return SimpleNamespace(returncode=0, stdout=self.dump)
        service = args[args.index("-s") + 1]
        if service in self.items:
            return SimpleNamespace(returncode=0, stdout=self.items[service] + "\n")
        return SimpleNamespace(returncode=44, stdout="")


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A stand-in machine: home and Claude's config folder in tmp_path, a
    chosen platform, and a keychain command that is never the real one."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(quota.Path, "home", lambda: home)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    keychain = Keychain()

    def use(platform: str = "linux", chain: Keychain | None = None):
        nonlocal keychain
        keychain = chain or keychain
        monkeypatch.setattr(quota, "sys", SimpleNamespace(platform=platform))
        monkeypatch.setattr(
            quota,
            "subprocess",
            SimpleNamespace(run=keychain.run, TimeoutExpired=subprocess.TimeoutExpired),
        )
        return keychain

    use()
    return SimpleNamespace(home=home, config=tmp_path / "claude-config", use=use)


def test_the_token_comes_from_the_config_folder_first(machine):
    _credentials(machine.config, TOKEN)
    _credentials(machine.home / ".claude", "other-token")
    assert quota.get_oauth_token() == TOKEN


def test_the_default_folder_is_the_fallback(machine):
    _credentials(machine.config, "")
    _credentials(machine.home / ".claude", TOKEN)
    assert quota.get_oauth_token() == TOKEN


def test_off_a_mac_no_keychain_is_asked(machine):
    keychain = machine.use("linux")
    assert quota.get_oauth_token() is None
    assert keychain.calls == []


def test_on_a_mac_every_claude_keychain_item_is_tried(machine):
    dump = "\n".join(
        [
            '    "svce"<blob>="Claude Code-credentials"',
            '    "svce"<blob>="Claude Code-credentials-53f815ad"',
            '    "svce"<blob>="Unrelated App"',
            '    "acct"<blob>="someone"',
        ]
    )
    items = {
        "Claude Code-credentials": json.dumps({"claudeAiOauth": {"accessToken": ""}}),
        "Claude Code-credentials-53f815ad": json.dumps({"claudeAiOauth": {"accessToken": TOKEN}}),
    }
    keychain = machine.use("darwin", Keychain(items=items, dump=dump))
    assert quota.get_oauth_token() == TOKEN
    assert keychain.calls == [
        ["security", "dump-keychain"],
        ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
        ["security", "find-generic-password", "-s", "Claude Code-credentials-53f815ad", "-w"],
    ]


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("security", 5), OSError("gone")])
def test_a_keychain_that_fails_means_no_token(machine, error):
    keychain = machine.use("darwin", Keychain(error=error))
    assert quota.get_oauth_token() is None
    assert len(keychain.calls) == 2  # the listing, then the default item


def test_a_damaged_credentials_file_means_no_token_not_a_crash(machine):
    """The module promises every failure degrades to None. A credentials
    file that isn't UTF-8 raises UnicodeDecodeError, which the OSError
    handler around the read does not catch."""
    machine.config.mkdir()
    (machine.config / ".credentials.json").write_bytes(b'{"claudeAiOauth": "\xff\xfe"}')
    assert quota.get_oauth_token() is None


# ── The Claude usage gauge: the request and its cache ──


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def gauge(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(quota, "time", clock)
    monkeypatch.setattr(quota, "get_oauth_token", lambda: TOKEN)
    return clock


USAGE = {
    "five_hour": {"utilization": 41.5, "resets_at": "2026-12-13T15:00:00Z"},
    "seven_day": {"utilization": 12, "resetsAt": "2026-12-18T00:00:00Z"},
    "seven_day_opus": None,
    "new_window": {"utilization": 3},
}


@pytest.mark.asyncio
async def test_the_usage_request_and_answer(monkeypatch, gauge):
    web = patch_http(monkeypatch, quota, lambda request: json_response(USAGE))
    assert await quota.QuotaClient().get_utilization() == {
        "five_hour": {"utilization": 41.5, "resets_at": "2026-12-13T15:00:00Z"},
        "seven_day": {"utilization": 12.0, "resets_at": "2026-12-18T00:00:00Z"},
    }
    (request,) = web.requests
    assert (request.method, str(request.url)) == ("GET", quota.USAGE_URL)
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["anthropic-beta"] == quota.OAUTH_BETA_HEADER
    assert web.client_kwargs[0]["timeout"] == quota.REQUEST_TIMEOUT


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401, json={"error": "expired"}),
        httpx.Response(429, json={"error": "slow down"}),
        httpx.Response(503, text="unavailable"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=[USAGE]),
        httpx.Response(200, json={"five_hour": {"utilization": "high"}}),
        httpx.ReadTimeout("timed out"),
    ],
)
@pytest.mark.asyncio
async def test_any_failure_is_none(monkeypatch, gauge, answer):
    def handler(request):
        if isinstance(answer, Exception):
            raise answer
        return answer

    patch_http(monkeypatch, quota, handler)
    assert await quota.QuotaClient().get_utilization() is None


@pytest.mark.asyncio
async def test_no_token_means_no_request(monkeypatch, gauge):
    monkeypatch.setattr(quota, "get_oauth_token", lambda: None)
    web = patch_http(monkeypatch, quota, lambda request: json_response(USAGE))
    assert await quota.QuotaClient().get_utilization() is None
    assert web.requests == []


@pytest.mark.asyncio
async def test_answers_are_cached_five_minutes_and_failures_one(monkeypatch, gauge):
    answers = [json_response(USAGE), httpx.Response(500), json_response(USAGE)]
    web = patch_http(monkeypatch, quota, lambda request: answers.pop(0))
    client = quota.QuotaClient()
    assert await client.get_utilization()
    gauge.now += quota.CACHE_TTL_OK - 1
    assert await client.get_utilization()
    assert len(web.requests) == 1
    gauge.now += 2
    assert await client.get_utilization() is None
    gauge.now += quota.CACHE_TTL_FAIL - 1
    assert await client.get_utilization() is None
    assert len(web.requests) == 2
    gauge.now += 2
    assert await client.get_utilization()
    assert len(web.requests) == 3


# ── The email signature's image and links ──


def test_a_web_address_with_nothing_after_the_scheme_is_left_as_text():
    assert sig._paragraph("See https://. or https://example.com.") == (
        'See https://. or <a href="https://example.com">https://example.com</a>.'
    )


@pytest.mark.parametrize(
    "data",
    [
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 20,  # a segment that runs into junk
        b"\xff\xd8" + b"\x00" * 30,  # no marker where one belongs
    ],
)
def test_a_damaged_jpeg_has_no_size(data):
    assert sig._image_size(data, "image/jpeg") is None
