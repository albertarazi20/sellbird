"""Email finding and checking, against stand-ins for every outside service it
calls: Hunter (domain search and verifier), Reoon, ZeroBounce, DNS (the MX
lookup) and a mail server (the SMTP check). Each test checks the request
Sellbird builds, what it makes of each kind of answer, and what it stores,
read back from the database with SQL.

The rule under all of it (CLAUDE.md, the module docstring): every address is
graded honestly, and only a confirmed one is sendable. A guess never is.
Every name, address and key here is made up."""

from __future__ import annotations

import re

import dns.resolver
import httpx
import pytest

from sellbird.agents import sender
from sellbird.integrations import email_finder as ef
from tests.helpers.backend_services import (
    DNS_TIMEOUT,
    Env,
    FakeMailServer,
    FakeResolver,
    mx,
    patch_http,
    patch_smtp,
)
from tests.helpers.db import count, one, setting

HUNTER_KEY = "hunter-test-key-0001"
REOON_KEY = "reoon-test-key-0002"
ZB_KEY = "zerobounce-test-key-0003"
DOMAIN = "example.test"
PAT = "pat.example@example.test"
GOOGLE_MX = "aspmx.l.google.com"
SMALL_MX = "mail.example.test"


@pytest.fixture(autouse=True)
def resolver(monkeypatch):
    """DNS answers only what a test tells it to, no MX answer is remembered
    from another test, and no Hunter key or plan leaks in from the shell."""
    fake = FakeResolver()
    monkeypatch.setattr(ef.dns.resolver, "resolve", fake.resolve)
    monkeypatch.setattr(ef, "_mx_cache", {})
    monkeypatch.delenv("HUNTER_API_KEY", raising=False)
    monkeypatch.delenv("HUNTER_MONTHLY_SEARCHES", raising=False)
    return fake


@pytest.fixture(autouse=True)
def mail_server(monkeypatch):
    """Port 25 is blocked unless a test sets up a mail server of its own."""
    return patch_smtp(monkeypatch, ef, FakeMailServer(connect_error=OSError("port 25 blocked")))


def _mail_host(resolver, host: str, domain: str = DOMAIN) -> None:
    resolver.answers[(domain, "MX")] = mx((10, host + "."))


def _reply(spec, request: httpx.Request) -> httpx.Response:
    if isinstance(spec, BaseException):
        raise spec
    if callable(spec):
        return spec(request)
    status, body = spec if isinstance(spec, tuple) else (200, spec)
    if isinstance(body, str):
        return httpx.Response(status, text=body)
    return httpx.Response(status, json=body)


def _services(*, search=None, hunter=None, reoon=None, zerobounce=None):
    """One handler for every verifier. Each answer is a JSON body, a
    (status, body) pair, a text body, an exception to raise, or a callable.
    A service a test didn't expect to be called fails it."""

    def handler(request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        spec = {
            ("api.hunter.io", "/v2/domain-search"): search,
            ("api.hunter.io", "/v2/email-verifier"): hunter,
            ("emailverifier.reoon.com", "/api/v1/verify"): reoon,
            ("api.zerobounce.net", "/v2/validate"): zerobounce,
        }.get((host, path))
        if spec is None:
            raise AssertionError(f"unexpected request to {host}{path}")
        return _reply(spec, request)

    return handler


def _hosts(web) -> list[str]:
    return [r.url.host + r.url.path for r in web.requests]


def _pattern_row(state, domain: str = DOMAIN) -> dict | None:
    return one(state.db_path, "SELECT * FROM email_patterns WHERE domain = ?", (domain,))


# ── The MX lookup ──


@pytest.mark.asyncio
async def test_the_mx_lookup_takes_the_preferred_host_and_remembers_it(resolver):
    resolver.answers[(DOMAIN, "MX")] = mx(
        (20, "backup.example.test."), (5, "primary.example.test.")
    )
    assert await ef.get_mx_host("https://www.Example.TEST/contact?x=1") == "primary.example.test"
    assert await ef.get_mx_host(DOMAIN) == "primary.example.test"
    assert [(name, rtype) for name, rtype, _ in resolver.calls] == [(DOMAIN, "MX")]


@pytest.mark.parametrize("missing", [dns.resolver.NXDOMAIN, dns.resolver.NoAnswer])
@pytest.mark.asyncio
async def test_a_domain_without_mail_is_none_and_remembered(resolver, missing):
    resolver.answers[(DOMAIN, "MX")] = missing
    assert await ef.get_mx_host(DOMAIN) is None
    assert await ef.get_mx_host(DOMAIN) is None
    assert len(resolver.calls) == 1


@pytest.mark.asyncio
async def test_an_empty_domain_is_never_looked_up(resolver):
    assert await ef.get_mx_host("") is None
    assert await ef.get_mx_host("https://") is None
    assert resolver.calls == []


@pytest.mark.asyncio
async def test_a_dns_timeout_is_not_taken_for_a_domain_without_mail(resolver, state):
    """A lookup that timed out says nothing about the domain. find_email
    says "no MX: cannot receive mail at all" and grades the person invalid,
    and the failure is cached, so the next lookup never happens either."""
    _mail_host(resolver, GOOGLE_MX)
    resolver.answers[(DOMAIN, "MX")] = DNS_TIMEOUT()
    first = await ef.find_email("Pat", "Example", DOMAIN, verify=False, state=state)
    _mail_host(resolver, GOOGLE_MX)  # DNS is back
    second = await ef.find_email("Pat", "Example", DOMAIN, verify=False, state=state)
    assert (first.status, second.status, second.mx_type) == ("guess", "guess", "google")


# ── Hunter's domain search: the pattern ──


@pytest.mark.asyncio
async def test_hunter_domain_search_request_and_pattern(monkeypatch):
    web = patch_http(
        monkeypatch,
        ef,
        _services(search={"data": {"pattern": "{f}{last}", "emails": [{}, {}, {}]}}),
    )
    pattern, confidence = await ef._hunter_domain_pattern(DOMAIN, HUNTER_KEY)
    assert pattern == "{fi}{l}" and confidence == pytest.approx(0.85)
    (request,) = web.requests
    assert request.method == "GET"
    assert str(request.url.copy_with(query=None)) == "https://api.hunter.io/v2/domain-search"
    assert dict(request.url.params) == {"domain": DOMAIN, "limit": "1"}
    assert request.headers["x-api-key"] == HUNTER_KEY
    assert HUNTER_KEY not in str(request.url)
    assert web.client_kwargs[0]["timeout"] == ef.API_TIMEOUT


@pytest.mark.asyncio
async def test_hunters_confidence_grows_with_its_evidence_and_is_capped(monkeypatch):
    patch_http(
        monkeypatch,
        ef,
        _services(search={"data": {"pattern": "{first}.{last}", "emails": [{}] * 40}}),
    )
    assert await ef._hunter_domain_pattern(DOMAIN, HUNTER_KEY) == ("{f}.{l}", 0.95)


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"pattern": None, "emails": []}},
        {"data": {"pattern": "{first}{l}"}},  # a format Sellbird has no name for
        {"data": None},
        {},
        "null",  # JSON null
    ],
)
@pytest.mark.asyncio
async def test_hunter_without_a_usable_pattern_answers_none(monkeypatch, body):
    patch_http(monkeypatch, ef, _services(search=body))
    assert await ef._hunter_domain_pattern(DOMAIN, HUNTER_KEY) is None


@pytest.mark.asyncio
async def test_fields_hunter_adds_later_are_ignored(monkeypatch):
    body = {
        "data": {"pattern": "{last}", "emails": [{"value": "x"}], "new_field": {"a": 1}},
        "meta": {"results": 1},
    }
    patch_http(monkeypatch, ef, _services(search=body))
    assert await ef._hunter_domain_pattern(DOMAIN, HUNTER_KEY) == ("{l}", 0.75)


@pytest.mark.asyncio
async def test_a_garbled_hunter_answer_is_transient(monkeypatch):
    patch_http(monkeypatch, ef, _services(search="<html>Bad gateway</html>"))
    with pytest.raises(ef.HunterUnavailable, match="bad JSON"):
        await ef._hunter_domain_pattern(DOMAIN, HUNTER_KEY)


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout(f"read timed out: /v2/domain-search?api_key={HUNTER_KEY}"),
        httpx.ConnectError(f"connect failed: /v2/domain-search?api_key={HUNTER_KEY}"),
    ],
)
@pytest.mark.asyncio
async def test_a_hunter_network_failure_is_transient_and_hides_the_key(monkeypatch, error):
    patch_http(monkeypatch, ef, _services(search=error))
    with pytest.raises(ef.HunterUnavailable) as raised:
        await ef._hunter_domain_pattern(DOMAIN, HUNTER_KEY)
    assert HUNTER_KEY not in str(raised.value) and "***" in str(raised.value)


@pytest.mark.parametrize("status, asked", [(401, 1), (403, 2), (429, 2), (503, 2)])
@pytest.mark.asyncio
async def test_a_refused_key_or_rate_limit_is_not_an_answer_about_the_domain(
    monkeypatch, resolver, state, status, asked
):
    """A refused key (401), a rate limit (403, 429) or an outage says nothing
    about the domain: it isn't remembered as having no pattern. A refused key
    stays refused, so Hunter isn't asked again until Sellbird restarts."""
    monkeypatch.setenv("HUNTER_API_KEY", HUNTER_KEY)
    _mail_host(resolver, GOOGLE_MX)
    web = patch_http(monkeypatch, ef, _services(search=(status, {"errors": [{"id": "x"}]})))
    await ef.find_email("Pat", "Example", DOMAIN, verify=False, state=state)
    assert _pattern_row(state)["source"] == "default"
    await ef.find_email("Lee", "Sample", DOMAIN, verify=False, state=state)
    assert len(web.requests) == asked
    assert setting(state.db_path, ef._hunter_usage_key()) == str(asked)


@pytest.mark.parametrize("status", sorted(ef.HUNTER_NOTHING_FOR_DOMAIN))
@pytest.mark.asyncio
async def test_hunter_refusing_the_domain_itself_is_remembered_like_no_pattern(
    monkeypatch, resolver, state, status
):
    monkeypatch.setenv("HUNTER_API_KEY", HUNTER_KEY)
    _mail_host(resolver, GOOGLE_MX)
    web = patch_http(monkeypatch, ef, _services(search=(status, {"errors": [{"id": "x"}]})))
    await ef.find_email("Pat", "Example", DOMAIN, verify=False, state=state)
    await ef.find_email("Lee", "Sample", DOMAIN, verify=False, state=state)
    assert _pattern_row(state)["source"] == "default_after_hunter"
    assert len(web.requests) == 1
    assert setting(state.db_path, ef._hunter_usage_key()) == "1"


@pytest.mark.asyncio
async def test_find_email_stores_hunters_pattern_and_counts_the_search(
    monkeypatch, resolver, state
):
    monkeypatch.setenv("HUNTER_API_KEY", HUNTER_KEY)
    _mail_host(resolver, GOOGLE_MX)
    web = patch_http(
        monkeypatch, ef, _services(search={"data": {"pattern": "{first}", "emails": [{}]}})
    )
    result = await ef.find_email("Pat", "Example", DOMAIN, verify=False, state=state)
    assert (result.email, result.status, result.pattern) == ("pat@example.test", "guess", "{f}")
    row = _pattern_row(state)
    assert (row["pattern"], row["source"], row["mx_type"], row["is_catch_all"]) == (
        "{f}",
        "hunter_domain_search",
        "google",
        -1,
    )
    assert row["confidence"] == pytest.approx(0.75)
    assert setting(state.db_path, ef._hunter_usage_key()) == "1"
    # The next person at the same company comes from the stored pattern.
    other = await ef.find_email("Lee", "Sample", DOMAIN, verify=False, state=state)
    assert other.email == "lee@example.test"
    assert len(web.requests) == 1
    assert setting(state.db_path, ef._hunter_usage_key()) == "1"


@pytest.mark.asyncio
async def test_hunter_answering_no_pattern_is_remembered_and_not_paid_for_again(
    monkeypatch, resolver, state
):
    monkeypatch.setenv("HUNTER_API_KEY", HUNTER_KEY)
    _mail_host(resolver, GOOGLE_MX)
    web = patch_http(monkeypatch, ef, _services(search={"data": {"pattern": None}}))
    await ef.find_email("Pat", "Example", DOMAIN, verify=False, state=state)
    await ef.find_email("Lee", "Sample", DOMAIN, verify=False, state=state)
    row = _pattern_row(state)
    assert (row["pattern"], row["source"]) == ("{f}.{l}", "default_after_hunter")
    assert row["confidence"] == pytest.approx(0.3)
    assert len(web.requests) == 1
    assert setting(state.db_path, ef._hunter_usage_key()) == "1"


@pytest.mark.asyncio
async def test_a_failed_search_still_counts_and_is_not_remembered(monkeypatch, resolver, state):
    """The search is counted before the request (record_hunter_search), so
    one that fails mid-flight still uses up the month's allowance."""
    monkeypatch.setenv("HUNTER_API_KEY", HUNTER_KEY)
    _mail_host(resolver, GOOGLE_MX)
    patch_http(monkeypatch, ef, _services(search=(503, {"errors": []})))
    await ef.find_email("Pat", "Example", DOMAIN, verify=False, state=state)
    assert setting(state.db_path, ef._hunter_usage_key()) == "1"
    assert _pattern_row(state)["source"] == "default"


# ── Hunter's monthly allowance ──


@pytest.mark.parametrize(
    ("plan", "cap"), [("", 25), ("500", 500), ("-5", 0), ("lots", 25), (" 40 ", 40)]
)
@pytest.mark.asyncio
async def test_the_hunter_allowance_follows_the_plan_setting(monkeypatch, state, plan, cap):
    monkeypatch.setenv("HUNTER_MONTHLY_SEARCHES", plan)
    assert await ef.hunter_searches_remaining(None) == cap
    await state.set_setting(ef._hunter_usage_key(), "3")
    assert await ef.hunter_searches_remaining(state) == max(cap - 3, 0)


@pytest.mark.asyncio
async def test_an_unreadable_count_is_read_as_none_used(state):
    await state.set_setting(ef._hunter_usage_key(), "not-a-number")
    assert await ef.hunter_searches_remaining(state) == 25
    await ef.record_hunter_search(state)
    assert setting(state.db_path, ef._hunter_usage_key()) == "1"


@pytest.mark.asyncio
async def test_a_database_that_cannot_count_spends_nothing():
    class Broken:
        async def get_setting(self, *a, **kw):
            raise RuntimeError("database is locked")

        async def increment_setting(self, *a, **kw):
            raise RuntimeError("database is locked")

    assert await ef.hunter_searches_remaining(Broken()) == 0
    await ef.record_hunter_search(Broken())  # swallowed, never raised
    await ef.record_hunter_search(None)


@pytest.mark.asyncio
async def test_a_used_up_allowance_makes_no_request(monkeypatch, resolver, state):
    monkeypatch.setenv("HUNTER_API_KEY", HUNTER_KEY)
    monkeypatch.setenv("HUNTER_MONTHLY_SEARCHES", "0")
    _mail_host(resolver, GOOGLE_MX)
    web = patch_http(monkeypatch, ef, _services())
    result = await ef.find_email("Pat", "Example", DOMAIN, verify=False, state=state)
    assert result.email == PAT and web.requests == []
    assert count(state.db_path, "settings", "key LIKE 'hunter_domain_search_count:%'") == 0
    assert _pattern_row(state)["source"] == "default"


# ── Hunter's people at a domain ──


@pytest.mark.asyncio
async def test_hunter_people_request_and_answer(monkeypatch):
    people = [{"value": "lee@example.test", "first_name": "Lee", "position": "Owner"}]
    web = patch_http(monkeypatch, ef, _services(search={"data": {"emails": people}}))
    assert await ef.hunter_domain_people(DOMAIN, HUNTER_KEY) == people
    assert await ef.hunter_domain_people(DOMAIN, HUNTER_KEY, limit=3) == people
    assert [r.url.params["limit"] for r in web.requests] == ["10", "3"]
    assert all(r.headers["x-api-key"] == HUNTER_KEY for r in web.requests)
    assert all("api_key" not in r.url.params for r in web.requests)


@pytest.mark.parametrize(
    "answer",
    [
        (401, {"errors": []}),
        (429, {"errors": []}),
        (500, {"errors": []}),
        "not json",
        {"data": {"emails": "lee@example.test"}},
        {"data": None},
        httpx.ReadTimeout("timed out"),
    ],
)
@pytest.mark.asyncio
async def test_hunter_people_fail_quietly(monkeypatch, answer):
    patch_http(monkeypatch, ef, _services(search=answer))
    assert await ef.hunter_domain_people(DOMAIN, HUNTER_KEY) is None


# ── Reoon ──


@pytest.mark.asyncio
async def test_reoon_request(monkeypatch):
    web = patch_http(monkeypatch, ef, _services(reoon={"status": "safe"}))
    assert await ef.verify_reoon(PAT, REOON_KEY) == {"status": "safe", "catch_all": False}
    (request,) = web.requests
    assert request.method == "GET"
    assert str(request.url.copy_with(query=None)) == "https://emailverifier.reoon.com/api/v1/verify"
    assert dict(request.url.params) == {"email": PAT, "key": REOON_KEY, "mode": "power"}


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"status": "safe", "is_catch_all": False}, "verified"),
        ({"status": "SAFE", "is_catch_all": True}, "risky"),
        ({"status": "catch_all"}, "risky"),
        ({"status": "role_account", "is_deliverable": True}, "verified"),
        ({"status": "role_account", "is_deliverable": "true"}, None),
        ({"status": "role_account"}, None),
        ({"status": "invalid"}, "invalid"),
        ({"status": "disabled"}, "invalid"),
        ({"status": "disposable"}, "invalid"),
        ({"status": "spamtrap"}, "invalid"),
        ({"status": "inbox_full"}, None),
        ({"status": "unknown"}, None),
        ({"status": None, "credits_left": 12, "new_field": [1]}, None),
    ],
)
@pytest.mark.asyncio
async def test_reoon_verdicts(monkeypatch, body, status):
    patch_http(monkeypatch, ef, _services(reoon=body))
    verdict = await ef.verify_reoon(PAT, REOON_KEY)
    assert ef._status_from_verdict(verdict) == status


@pytest.mark.parametrize(
    "answer",
    [
        (401, {"status": "error", "reason": "Invalid API key"}),
        (429, {"status": "error", "reason": "Daily limit reached"}),
        (500, "Internal Server Error"),
        "<html>maintenance</html>",
        ["safe"],
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("connection refused"),
    ],
)
@pytest.mark.asyncio
async def test_reoon_failures_are_no_verdict(monkeypatch, answer):
    patch_http(monkeypatch, ef, _services(reoon=answer))
    assert await ef.verify_reoon(PAT, REOON_KEY) is None


# ── ZeroBounce ──


@pytest.mark.asyncio
async def test_zerobounce_request(monkeypatch):
    web = patch_http(monkeypatch, ef, _services(zerobounce={"status": "valid"}))
    assert await ef.verify_zerobounce(PAT, ZB_KEY) == {"status": "valid", "catch_all": False}
    (request,) = web.requests
    assert request.method == "GET"
    assert str(request.url.copy_with(query=None)) == "https://api.zerobounce.net/v2/validate"
    assert dict(request.url.params) == {"email": PAT, "api_key": ZB_KEY}


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"status": "valid", "sub_status": ""}, "verified"),
        ({"status": "Catch-All", "sub_status": ""}, "risky"),
        ({"status": "valid", "sub_status": "catch-all"}, "risky"),
        ({"status": "invalid", "sub_status": "mailbox_not_found"}, "invalid"),
        ({"status": "spamtrap"}, "invalid"),
        ({"status": "unknown", "sub_status": "timeout_exceeded"}, None),
        # ZeroBounce reports a bad key or no credits as a 200 with an error.
        ({"error": "Invalid API key or your account ran out of credits"}, None),
    ],
)
@pytest.mark.asyncio
async def test_zerobounce_verdicts(monkeypatch, body, status):
    patch_http(monkeypatch, ef, _services(zerobounce=body))
    assert ef._status_from_verdict(await ef.verify_zerobounce(PAT, ZB_KEY)) == status


@pytest.mark.parametrize(
    "answer",
    [
        (400, {"error": "bad request"}),
        (429, {"error": "too many requests"}),
        (502, "Bad Gateway"),
        "not json",
        [{"status": "valid"}],
        httpx.ReadTimeout("timed out"),
    ],
)
@pytest.mark.asyncio
async def test_zerobounce_failures_are_no_verdict(monkeypatch, answer):
    patch_http(monkeypatch, ef, _services(zerobounce=answer))
    assert await ef.verify_zerobounce(PAT, ZB_KEY) is None


@pytest.mark.parametrize(
    "body",
    [
        {"status": "do_not_mail", "sub_status": "toxic"},
        {"status": "do_not_mail", "sub_status": "possible_trap"},
        {"status": "abuse", "sub_status": ""},
    ],
)
@pytest.mark.asyncio
async def test_an_address_zerobounce_says_not_to_mail_is_never_verified(
    monkeypatch, resolver, state, body
):
    """ZeroBounce's do_not_mail and abuse are verdicts, not "can't tell".
    Read as inconclusive, the next verifier gets asked, and its "safe"
    makes the address verified and sendable."""
    _mail_host(resolver, GOOGLE_MX)
    patch_http(monkeypatch, ef, _services(zerobounce=body, reoon={"status": "safe"}))
    result = await ef.find_email(
        "Pat", "Example", DOMAIN, env=Env(reoon=REOON_KEY, zerobounce=ZB_KEY), state=state
    )
    assert result.status == "invalid" and not result.sendable


# ── Hunter's verifier ──


@pytest.mark.asyncio
async def test_hunter_verifier_request(monkeypatch):
    web = patch_http(monkeypatch, ef, _services(hunter={"data": {"status": "valid"}}))
    assert await ef.verify_hunter(PAT, HUNTER_KEY) == {"status": "valid", "catch_all": False}
    (request,) = web.requests
    assert str(request.url.copy_with(query=None)) == "https://api.hunter.io/v2/email-verifier"
    assert dict(request.url.params) == {"email": PAT}
    assert request.headers["x-api-key"] == HUNTER_KEY


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"data": {"status": "valid"}}, "verified"),
        ({"data": {"result": "deliverable"}}, "verified"),
        ({"data": {"status": "accept_all", "accept_all": True}}, "risky"),
        ({"data": {"status": "accept_all"}}, "risky"),  # the word alone is enough
        ({"data": {"status": "invalid"}}, "invalid"),
        ({"data": {"status": "disposable"}}, "invalid"),
        ({"data": {"status": "webmail"}}, None),
        ({"data": {"status": "unknown", "score": 40, "sources": []}}, None),
        ({"data": None}, None),
    ],
)
@pytest.mark.asyncio
async def test_hunter_verifier_verdicts(monkeypatch, body, status):
    patch_http(monkeypatch, ef, _services(hunter=body))
    assert ef._status_from_verdict(await ef.verify_hunter(PAT, HUNTER_KEY)) == status


@pytest.mark.parametrize(
    "answer",
    [
        (202, {"data": {"status": "valid"}}),  # still checking: not an answer yet
        (222, {"errors": []}),
        (401, {"errors": []}),
        (403, {"errors": []}),
        (429, {"errors": []}),
        (451, {"errors": []}),
        "not json",
        httpx.ConnectTimeout("timed out"),
    ],
)
@pytest.mark.asyncio
async def test_hunter_verifier_failures_are_no_verdict(monkeypatch, answer):
    patch_http(monkeypatch, ef, _services(hunter=answer))
    assert await ef.verify_hunter(PAT, HUNTER_KEY) is None


# ── The SMTP check ──


@pytest.mark.asyncio
async def test_the_smtp_check_asks_the_mail_server_on_port_25(monkeypatch, resolver):
    _mail_host(resolver, SMALL_MX)
    server = patch_smtp(monkeypatch, ef, FakeMailServer(default=250))
    assert await ef.verify_email_smtp(PAT) is True
    assert server.sessions == [(SMALL_MX, 25, 10)]
    assert "MAIL FROM:<verify@example.com>" in server.commands
    assert f"RCPT TO:<{PAT}>" in server.commands
    assert server.quits == 1


@pytest.mark.parametrize("code", [550, 551, 553])
@pytest.mark.asyncio
async def test_a_mailbox_the_server_refuses_is_reported_refused(monkeypatch, resolver, code):
    """verify_email_smtp promises False for a rejection. aiosmtplib raises
    SMTPRecipientRefused for any RCPT answer but 250/251, so the code check
    after rcpt() never sees a 550, and the except turns it into None."""
    _mail_host(resolver, SMALL_MX)
    patch_smtp(monkeypatch, ef, FakeMailServer(default=code))
    assert await ef.verify_email_smtp(PAT) is False


@pytest.mark.parametrize("code", [450, 452])
@pytest.mark.asyncio
async def test_a_temporary_smtp_answer_is_inconclusive(monkeypatch, resolver, code):
    _mail_host(resolver, SMALL_MX)
    patch_smtp(monkeypatch, ef, FakeMailServer(default=code))
    assert await ef.verify_email_smtp(PAT) is None


@pytest.mark.asyncio
async def test_a_blocked_port_is_inconclusive(resolver, mail_server):
    _mail_host(resolver, SMALL_MX)
    assert await ef.verify_email_smtp(PAT) is None
    assert mail_server.sessions == [(SMALL_MX, 25, 10)] and mail_server.quits == 1


@pytest.mark.asyncio
async def test_no_address_or_no_mail_server_means_no_connection(resolver, mail_server):
    assert await ef.verify_email_smtp("not-an-address") is False
    assert await ef.verify_email_smtp(PAT) is None  # the domain has no MX
    assert mail_server.sessions == []


@pytest.mark.asyncio
async def test_the_catch_all_probe_uses_an_address_nobody_has(monkeypatch, resolver):
    _mail_host(resolver, SMALL_MX)
    server = patch_smtp(monkeypatch, ef, FakeMailServer(default=250))
    assert await ef.detect_catch_all("https://www.example.test/") is True
    (probe,) = [c for c in server.commands if c.startswith("RCPT")]
    assert re.fullmatch(r"RCPT TO:<zz-no-such-user-\d{5}@example\.test>", probe)


# ── Which verifier is asked, and in what order ──


@pytest.mark.asyncio
async def test_a_small_server_that_knows_its_mailboxes_confirms_one(
    monkeypatch, resolver, mail_server, state
):
    _mail_host(resolver, SMALL_MX)
    server = patch_smtp(monkeypatch, ef, FakeMailServer(answers={PAT: 250}, default=550))
    result = await ef.find_email("Pat", "Example", DOMAIN, env=Env(), state=state)
    assert (result.email, result.status, result.mx_type) == (PAT, "verified", "other")
    assert len(server.sessions) == 2  # the address, then a made-up one
    assert _pattern_row(state)["is_catch_all"] == -1


@pytest.mark.asyncio
async def test_a_small_server_that_accepts_anyone_is_a_catch_all(monkeypatch, resolver, state):
    _mail_host(resolver, SMALL_MX)
    patch_smtp(monkeypatch, ef, FakeMailServer(default=250))
    result = await ef.find_email("Pat", "Example", DOMAIN, env=Env(), state=state)
    assert result.status == "risky" and not result.sendable
    row = _pattern_row(state)
    assert (row["is_catch_all"], row["mx_type"]) == (1, "other")


@pytest.mark.asyncio
async def test_a_small_server_that_refuses_the_address_makes_it_invalid(
    monkeypatch, resolver, state
):
    """The same refusal as above, seen from find_email: the person comes
    back an honest guess instead of invalid."""
    _mail_host(resolver, SMALL_MX)
    patch_smtp(monkeypatch, ef, FakeMailServer(default=550))
    result = await ef.find_email("Pat", "Example", DOMAIN, env=Env(), state=state)
    assert result.status == "invalid"


@pytest.mark.asyncio
async def test_reoon_answers_first_for_a_small_server(monkeypatch, resolver, mail_server, state):
    _mail_host(resolver, SMALL_MX)
    web = patch_http(monkeypatch, ef, _services(reoon={"status": "safe"}))
    result = await ef.find_email("Pat", "Example", DOMAIN, env=Env(reoon=REOON_KEY), state=state)
    assert result.status == "verified"
    assert _hosts(web) == ["emailverifier.reoon.com/api/v1/verify"]
    assert mail_server.sessions == []


@pytest.mark.asyncio
async def test_a_small_server_falls_back_from_reoon_through_smtp_to_hunter(
    monkeypatch, resolver, mail_server, state
):
    monkeypatch.setenv("HUNTER_API_KEY", HUNTER_KEY)
    monkeypatch.setenv("HUNTER_MONTHLY_SEARCHES", "0")
    _mail_host(resolver, SMALL_MX)
    web = patch_http(
        monkeypatch,
        ef,
        _services(reoon={"status": "unknown"}, hunter={"data": {"status": "valid"}}),
    )
    result = await ef.find_email("Pat", "Example", DOMAIN, env=Env(reoon=REOON_KEY), state=state)
    assert result.status == "verified"
    assert _hosts(web) == [
        "emailverifier.reoon.com/api/v1/verify",
        "api.hunter.io/v2/email-verifier",
    ]
    assert len(mail_server.sessions) == 1  # tried, port blocked


@pytest.mark.asyncio
async def test_a_big_provider_asks_zerobounce_then_reoon_then_hunter_and_never_smtp(
    monkeypatch, resolver, mail_server, state
):
    monkeypatch.setenv("HUNTER_API_KEY", HUNTER_KEY)
    monkeypatch.setenv("HUNTER_MONTHLY_SEARCHES", "0")
    _mail_host(resolver, GOOGLE_MX)
    web = patch_http(
        monkeypatch,
        ef,
        _services(
            zerobounce={"status": "unknown"},
            reoon=(429, {"status": "error"}),
            hunter={"data": {"status": "valid"}},
        ),
    )
    env = Env(reoon=REOON_KEY, zerobounce=ZB_KEY)
    result = await ef.find_email("Pat", "Example", DOMAIN, env=env, state=state)
    assert result.status == "verified" and result.sendable
    assert _hosts(web) == [
        "api.zerobounce.net/v2/validate",
        "emailverifier.reoon.com/api/v1/verify",
        "api.hunter.io/v2/email-verifier",
    ]
    assert mail_server.sessions == []


@pytest.mark.asyncio
async def test_a_catch_all_verdict_stops_the_search_and_is_stored(monkeypatch, resolver, state):
    _mail_host(resolver, "example-test.mail.protection.outlook.com")
    web = patch_http(
        monkeypatch, ef, _services(zerobounce={"status": "catch-all"}, reoon={"status": "safe"})
    )
    env = Env(reoon=REOON_KEY, zerobounce=ZB_KEY)
    result = await ef.find_email("Pat", "Example", DOMAIN, env=env, state=state)
    assert (result.status, result.mx_type) == ("risky", "microsoft")
    assert _hosts(web) == ["api.zerobounce.net/v2/validate"]
    row = _pattern_row(state)
    assert (row["is_catch_all"], row["mx_type"]) == (1, "microsoft")


@pytest.mark.parametrize(
    ("reoon", "hunter"),
    [
        ({"status": "catch_all"}, None),
        ({"status": "unknown"}, {"data": {"status": "unknown", "accept_all": True}}),
    ],
)
@pytest.mark.asyncio
async def test_a_small_servers_catch_all_from_any_verifier_is_risky_and_stored(
    monkeypatch, resolver, state, reoon, hunter
):
    monkeypatch.setenv("HUNTER_API_KEY", HUNTER_KEY)
    monkeypatch.setenv("HUNTER_MONTHLY_SEARCHES", "0")
    _mail_host(resolver, SMALL_MX)
    patch_http(monkeypatch, ef, _services(reoon=reoon, hunter=hunter))
    result = await ef.find_email("Pat", "Example", DOMAIN, env=Env(reoon=REOON_KEY), state=state)
    assert result.status == "risky" and not result.sendable
    assert _pattern_row(state)["is_catch_all"] == 1


@pytest.mark.asyncio
async def test_every_verifier_down_leaves_an_honest_guess(monkeypatch, resolver, state):
    _mail_host(resolver, "mx1.pphosted.com")  # a security gateway
    patch_http(
        monkeypatch,
        ef,
        _services(zerobounce=httpx.ReadTimeout("timed out"), reoon=(500, "oops")),
    )
    env = Env(reoon=REOON_KEY, zerobounce=ZB_KEY)
    result = await ef.find_email("Pat", "Example", DOMAIN, env=env, state=state)
    assert (result.email, result.status, result.mx_type) == (PAT, "guess", "gateway")
    assert not result.sendable
    assert _pattern_row(state)["is_catch_all"] == -1


def test_only_a_verified_address_is_ever_sendable():
    """EmailResult.sendable and the Sender agree: a guess is never sent,
    even with send_to_risky on."""
    for status in ("verified", "risky", "guess", "invalid"):
        result = ef.EmailResult(email=PAT, status=status)
        assert result.sendable == (status in sender.SENDABLE_EMAIL_STATUSES)
    assert "guess" not in sender.SENDABLE_EMAIL_STATUSES_WITH_RISKY
    assert "invalid" not in sender.SENDABLE_EMAIL_STATUSES_WITH_RISKY


# ── find_email at its edges ──


@pytest.mark.parametrize(
    ("first", "last", "domain"), [("", "Example", DOMAIN), ("Pat", "", DOMAIN), ("Pat", "X", "")]
)
@pytest.mark.asyncio
async def test_a_missing_name_or_domain_is_invalid_without_a_lookup(resolver, first, last, domain):
    result = await ef.find_email(first, last, domain)
    assert (result.email, result.status) == ("", "invalid")
    assert resolver.calls == []


@pytest.mark.asyncio
async def test_no_mail_server_is_invalid_and_nothing_is_stored(resolver, state):
    result = await ef.find_email("Pat", "Example", DOMAIN, state=state)
    assert (result.email, result.status, result.mx_type) == (PAT, "invalid", "none")
    assert count(state.db_path, "email_patterns") == 0


@pytest.mark.asyncio
async def test_a_pattern_that_cannot_be_built_falls_back_to_the_default(resolver, state):
    _mail_host(resolver, GOOGLE_MX)
    await state.save_email_pattern(DOMAIN, pattern="{nick}", source="known_email", confidence=0.9)
    result = await ef.find_email("Pat", "Example", DOMAIN, verify=False, state=state)
    assert (result.email, result.pattern) == (PAT, "{f}.{l}")
    assert _pattern_row(state)["pattern"] == "{f}.{l}"


@pytest.mark.asyncio
async def test_a_database_that_fails_never_stops_the_lookup(monkeypatch, resolver):
    class Broken:
        async def get_email_pattern(self, domain):
            raise RuntimeError("database is locked")

        async def save_email_pattern(self, *a, **kw):
            raise RuntimeError("database is locked")

    _mail_host(resolver, GOOGLE_MX)
    patch_http(monkeypatch, ef, _services(zerobounce={"status": "catch-all"}))
    result = await ef.find_email(
        "Pat", "Example", DOMAIN, env=Env(zerobounce=ZB_KEY), state=Broken()
    )
    assert (result.email, result.status) == (PAT, "risky")


@pytest.mark.asyncio
async def test_accented_names_build_the_plain_letter_address(resolver, state):
    """_clean_name_part drops every letter outside a-z, so Zoé Échantillon gets
    zo.chantillon@ and her own published address is never recognised as hers.
    The French people finder hands over names like this one."""
    _mail_host(resolver, GOOGLE_MX)
    result = await ef.find_email("Zoé", "Échantillon", DOMAIN, verify=False, state=state)
    assert result.email == "zoe.echantillon@example.test"
    assert (
        ef.infer_pattern_from_email("zoe.echantillon@example.test", "Zoé", "Échantillon")
        == "{f}.{l}"
    )


# ── What one address teaches ──


@pytest.mark.parametrize(
    ("email", "first", "last"),
    [("no-at-sign", "Pat", "Example"), ("pat@example.test", "", "Example"), ("@x", "P", "E")],
)
def test_an_address_without_a_person_teaches_no_pattern(email, first, last):
    assert ef.infer_pattern_from_email(email, first, last) is None


@pytest.mark.parametrize("local", ["p.x", "pa-e", "info.desk", "sales_team", "a.b.c"])
def test_a_separated_address_that_is_not_a_name_teaches_nothing(local):
    assert ef.pattern_from_local(local) is None


@pytest.mark.parametrize(
    ("local", "people", "learned"),
    [
        ("pat", [("Pat", "Example")], ("{f}", 0.6)),
        ("pexample", [("Lee", "Example")], ("{fi}{l}", 0.6)),
        ("example", [("Lee", "Example")], ("{l}", 0.55)),
        ("zz", [("Pat", "Example")], None),  # too short to read
        ("nobody", [("Pat", "Example")], None),
        ("pat", [("", "")], None),
    ],
)
def test_a_dotless_address_is_read_against_the_names_on_the_site(local, people, learned):
    assert ef._disambiguate(local, people) == learned


# ── An address the company publishes ──


@pytest.mark.parametrize("address", ["", "no-at-sign", "nobody@"])
@pytest.mark.asyncio
async def test_a_published_address_without_a_domain_is_invalid(resolver, address):
    assert await ef.verify_published_address(address) == "invalid"
    assert resolver.calls == []


@pytest.mark.asyncio
async def test_a_published_address_at_a_domain_without_mail_is_invalid(resolver):
    assert await ef.verify_published_address("office@example.test") == "invalid"


@pytest.mark.asyncio
async def test_a_published_address_is_graded_like_any_other(monkeypatch, resolver):
    _mail_host(resolver, GOOGLE_MX)
    web = patch_http(monkeypatch, ef, _services(zerobounce={"status": "valid"}))
    graded = await ef.verify_published_address("  Office@Example.TEST ", Env(zerobounce=ZB_KEY))
    assert graded == "verified"
    assert web.requests[0].url.params["email"] == "office@example.test"
    # With no verifier at all it stays a guess, never verified.
    assert await ef.verify_published_address("office@example.test") == "guess"
