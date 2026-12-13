"""DNS and HTTP at the edge: the deliverability checks against a stand-in
for dnspython's resolver and for RDAP, and the public-website client against
crafted DNS answers.

The deliverability checks are read-only lookups (module docstring); a lookup
that fails is "unknown", never "missing". The public-website client connects
only to a checked public IP (sellbird/public_http.py). Every domain and
address here is made up or reserved for documentation (example.test,
192.0.2.0/24, 2001:db8::/32)."""

from __future__ import annotations

import asyncio
import socket
from datetime import date, timedelta

import httpx
import pytest
import pytest_asyncio

from sellbird import deliverability as d
from sellbird import public_http
from sellbird.config import WarmupConfig
from tests.helpers.backend_services import (
    DNS_TIMEOUT,
    NO_ANSWER,
    NO_NAMESERVERS,
    FakeResolver,
    a,
    mx,
    txt,
)

DOMAIN = "example.test"


@pytest.fixture
def dns(monkeypatch):
    fake = FakeResolver()
    monkeypatch.setattr(d.dns.resolver, "resolve", fake.resolve)
    return fake


# ── Lookups through dnspython ──


def test_every_lookup_has_a_time_limit(dns):
    dns.answers[(DOMAIN, "MX")] = mx((10, "mx1.example.test."))
    d.check_mx(DOMAIN)
    assert dns.calls == [(DOMAIN, "MX", {"lifetime": 8})]


def test_mx_lists_the_preferred_hosts_first(dns):
    dns.answers[(DOMAIN, "MX")] = mx(
        (30, "c.example.test."), (10, "a.example.test."), (20, "b.example.test."), (40, "d.test.")
    )
    check = d.check_mx(DOMAIN)
    assert (check.status, check.detail) == (d.OK, "a.example.test, b.example.test, c.example.test")


@pytest.mark.parametrize("missing", [NO_ANSWER, None])  # None: the name does not exist
def test_no_mx_is_a_failure(dns, missing):
    if missing is not None:
        dns.answers[(DOMAIN, "MX")] = missing
    check = d.check_mx(DOMAIN)
    assert (check.status, check.unknown) == (d.FAIL, False)
    assert d.how_to_fix(check, DOMAIN).startswith("Add the MX records")


@pytest.mark.parametrize("error", [DNS_TIMEOUT, NO_NAMESERVERS])
def test_a_failed_lookup_is_unknown_and_has_no_fix(dns, error):
    for rtype in ("MX", "TXT"):
        dns.answers[(DOMAIN, rtype)] = error
    dns.answers[(f"_dmarc.{DOMAIN}", "TXT")] = error
    for check in (d.check_mx(DOMAIN), d.check_spf(DOMAIN), d.check_dmarc(DOMAIN)):
        assert (check.status, check.unknown) == (d.INFO, True)
        assert error.__name__ in check.detail
        assert d.how_to_fix(check, DOMAIN) == ""


def test_a_long_spf_record_split_by_dns_is_read_whole(dns):
    includes = " ".join(f"ip4:192.0.2.{n}" for n in range(1, 40))
    record = f"v=spf1 {includes} include:_spf.example.test ~all"
    assert len(record) > 255
    dns.answers[(DOMAIN, "TXT")] = txt("google-site-verification=abc", record)
    check = d.check_spf(DOMAIN)
    assert (check.status, check.detail) == (d.OK, record)


@pytest.mark.parametrize(
    ("records", "status", "fix"),
    [
        ([], d.FAIL, "Add one TXT record on example.test"),
        (["v=spf1 -all", "v=spf1 ~all"], d.FAIL, "Keep one SPF record"),
        (["v=spf1 +all"], d.FAIL, "Change the ending of the SPF record to ~all."),
        (["v=spf1 include:a.example.test all"], d.FAIL, "Change the ending"),
        (
            ["v=spf1 " + " ".join(f"include:s{n}.example.test" for n in range(11)) + " ~all"],
            d.FAIL,
            "Remove the includes",
        ),
        (["v=spf1 include:a.example.test ?all"], d.WARN, "End the SPF record with ~all."),
        (["v=spf1 include:a.example.test"], d.WARN, "End the SPF record with ~all."),
        (["v=spf1 redirect=_spf.example.test"], d.OK, ""),
        (["V=SPF1 mx -all"], d.OK, ""),
    ],
)
def test_spf_verdicts_and_fixes(dns, records, status, fix):
    if records:
        dns.answers[(DOMAIN, "TXT")] = txt(*records)
    check = d.check_spf(DOMAIN)
    assert check.status == status
    assert d.how_to_fix(check, DOMAIN).startswith(fix) if fix else d.how_to_fix(check, DOMAIN) == ""


def test_the_fix_for_spf_follows_the_problem_not_the_records_own_words(dns):
    """how_to_fix reads the check's detail, and the detail quotes the
    record. A neutral ?all whose include happens to contain "lookups" is
    told to remove includes instead of to end with ~all."""
    dns.answers[(DOMAIN, "TXT")] = txt("v=spf1 include:lookups.example.test ?all")
    check = d.check_spf(DOMAIN)
    assert check.status == d.WARN
    assert d.how_to_fix(check, DOMAIN) == "End the SPF record with ~all."


@pytest.mark.parametrize(
    ("records", "status", "fix"),
    [
        ([], d.FAIL, "Add a TXT record at _dmarc.example.test"),
        (["v=DMARC1; p=none", "v=DMARC1; p=reject"], d.FAIL, "Keep one TXT record"),
        (["v=DMARC1; rua=mailto:dmarc@example.test"], d.WARN, "Add p=none"),
        (["v=DMARC1; p=none; rua=mailto:dmarc@example.test"], d.WARN, "Nothing to do while"),
        (["v=DMARC1; p=quarantine"], d.OK, ""),
        (["v=DMARC1;p = Reject ;"], d.OK, ""),
    ],
)
def test_dmarc_verdicts_and_fixes(dns, records, status, fix):
    if records:
        dns.answers[(f"_dmarc.{DOMAIN}", "TXT")] = txt(*records, "unrelated text")
    check = d.check_dmarc(DOMAIN)
    assert check.status == status
    assert d.how_to_fix(check, DOMAIN).startswith(fix) if fix else d.how_to_fix(check, DOMAIN) == ""


def test_dkim_with_a_named_selector_asks_only_for_it(dns):
    dns.answers[(f"sel9._domainkey.{DOMAIN}", "TXT")] = txt("v=DKIM1; k=rsa; p=MIIBIjANBg")
    assert d.check_dkim(DOMAIN, "sel9").status == d.OK
    assert [name for name, _, _ in dns.calls] == [f"sel9._domainkey.{DOMAIN}"]


def test_a_revoked_dkim_key_is_not_a_key(dns):
    dns.answers[(f"sel9._domainkey.{DOMAIN}", "TXT")] = txt("v=DKIM1; p=")
    check = d.check_dkim(DOMAIN, "sel9")
    assert check.status == d.FAIL
    assert d.how_to_fix(check, DOMAIN).startswith("Turn on DKIM signing")


def test_dkim_tries_every_common_selector_before_warning(dns):
    check = d.check_dkim(DOMAIN)
    assert check.status == d.WARN
    assert len(dns.calls) == len(d.COMMON_DKIM_SELECTORS)
    dns.calls.clear()
    dns.answers[(f"selector2._domainkey.{DOMAIN}", "TXT")] = txt("v=DKIM1; p=MIGf")
    assert d.check_dkim(DOMAIN).detail == "selector 'selector2' found"
    assert dns.calls[-1][0] == f"selector2._domainkey.{DOMAIN}"


def test_a_dkim_lookup_failure_stops_at_once(dns):
    dns.answers[(f"google._domainkey.{DOMAIN}", "TXT")] = DNS_TIMEOUT
    check = d.check_dkim(DOMAIN)
    assert check.unknown and len(dns.calls) == 1


# ── Blocklists ──


def test_the_sending_ip_is_looked_up_reversed_on_each_list(dns):
    dns.answers[("smtp.example.test", "A")] = a("192.0.2.10", "192.0.2.11")
    dns.answers[("10.2.0.192.zen.spamhaus.org", "A")] = a("127.255.255.254")
    dns.answers[("10.2.0.192.bl.spamcop.net", "A")] = a("127.0.0.2")
    zen, spamcop = d.check_ip_blocklists("smtp.example.test")
    assert (zen.status, spamcop.status) == (d.INFO, d.FAIL)
    assert "check.spamhaus.org" in zen.detail and spamcop.detail == "LISTED (127.0.0.2)"
    assert zen.name == "IP 192.0.2.10 zen.spamhaus.org"


def test_an_unlisted_ip_is_ok_and_an_unknown_host_is_said_so(dns):
    dns.answers[("smtp.example.test", "A")] = a("192.0.2.10")
    assert [c.status for c in d.check_ip_blocklists("smtp.example.test")] == [d.OK, d.OK]
    (unresolved,) = d.check_ip_blocklists("nowhere.example.test")
    assert (unresolved.status, unresolved.detail) == (
        d.INFO,
        "Couldn't resolve nowhere.example.test.",
    )
    dns.answers[("slow.example.test", "A")] = DNS_TIMEOUT
    (slow,) = d.check_ip_blocklists("slow.example.test")
    assert slow.unknown


def test_the_domain_is_looked_up_on_each_domain_list(dns):
    dns.answers[(f"{DOMAIN}.multi.uribl.com", "A")] = a("127.0.0.2")
    dns.answers[(f"{DOMAIN}.multi.surbl.org", "A")] = DNS_TIMEOUT
    by_zone = {c.name.split()[-1]: c for c in d.check_domain_blocklists(DOMAIN)}
    assert by_zone["dbl.spamhaus.org"].status == d.OK
    assert by_zone["multi.surbl.org"].unknown
    assert by_zone["multi.uribl.com"].detail == "LISTED (127.0.0.2)"


# ── Domain age, through RDAP ──


def _rdap(monkeypatch, answer):
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        if isinstance(answer, Exception):
            raise answer
        request = httpx.Request("GET", url)
        response = (
            answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)
        )
        response.request = request
        return response

    monkeypatch.setattr(d.httpx, "get", get)
    return calls


def _registered(days_ago: int) -> dict:
    day = date.today() - timedelta(days=days_ago)
    return {
        "events": [
            {"eventAction": "last changed", "eventDate": "2026-01-01T00:00:00Z"},
            {"eventAction": "registration", "eventDate": f"{day.isoformat()}T12:00:00Z"},
        ]
    }


@pytest.mark.parametrize(("days", "status"), [(10, d.FAIL), (60, d.WARN), (400, d.OK)])
def test_domain_age_from_the_registration_date(monkeypatch, days, status):
    calls = _rdap(monkeypatch, _registered(days))
    check = d.check_domain_age(DOMAIN)
    assert check.status == status and check.detail.startswith(f"{days} days (registered ")
    assert calls == [
        (f"https://rdap.org/domain/{DOMAIN}", {"timeout": 15, "follow_redirects": True})
    ]


@pytest.mark.parametrize(
    ("answer", "detail"),
    [
        ({"events": [{"eventAction": "expiration", "eventDate": "2030-01-01"}]}, "didn't publish"),
        ({"events": [{"eventAction": "registration", "eventDate": "last spring"}]}, "unreadable"),
        ({"unexpected": True}, "didn't publish"),
        (httpx.Response(404, json={"errorCode": 404}), "(HTTPStatusError)"),
        (httpx.Response(200, text="<html>rate limited</html>"), "(JSONDecodeError)"),
        (httpx.ReadTimeout("timed out"), "(ReadTimeout)"),
    ],
)
def test_domain_age_unknown_is_information_not_a_verdict(monkeypatch, answer, detail):
    _rdap(monkeypatch, answer)
    check = d.check_domain_age(DOMAIN)
    assert check.status == d.INFO and detail in check.detail


# ── Warmup and send history ──


def test_a_warmup_that_starts_later_and_one_at_full_volume():
    later = WarmupConfig(start_date="2026-12-20")
    check = d.check_warmup(later, 30, date(2026, 12, 13))
    assert (check.status, check.detail) == (d.WARN, "Starts 2026-12-20 (in 7 days).")
    done = WarmupConfig(start_date="2026-01-01", start_sends=5, daily_increase=3)
    check = d.check_warmup(done, 30, date(2026, 12, 13))
    assert check.status == d.OK and "(full volume)" in check.detail


@pytest.mark.parametrize(
    ("sent", "bounces", "status"),
    [(19, 5, d.INFO), (100, 3, d.OK), (100, 4, d.FAIL), (20, 0, d.OK)],
)
def test_bounce_rate(sent, bounces, status):
    check = d.check_send_history(sent, bounces)
    assert check.status == status and f"{bounces}" in check.detail


# ── The public-website client against crafted DNS answers ──


@pytest_asyncio.fixture
async def wire(monkeypatch):
    """getaddrinfo answers from ``answers`` (a host's list of sockaddrs, or
    an exception), and the socket transport is a recorder."""
    answers: dict = {}
    connected: list[httpx.Request] = []
    resolved: list[str] = []

    async def getaddrinfo(host, port, **kwargs):
        resolved.append(host)
        found = answers.get(host)
        if isinstance(found, Exception):
            raise found
        return [
            (
                socket.AF_INET6 if ":" in str(addr[0]) else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                addr,
            )
            for addr in found or []
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)

    def respond(request):
        connected.append(request)
        return httpx.Response(200, text="public page")

    monkeypatch.setattr(
        public_http.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond)
    )
    return answers, connected, resolved


@pytest.mark.parametrize(
    "sockaddr",
    [
        ("fe80::1%lo0", 443, 0, 1),  # a scoped link-local answer
        ("2001:db8::1%2", 443, 0, 2),  # scoped, even in a public-looking range
        (b"/var/run/socket",),  # not an IP at all
        (2130706433, 443),  # an integer, not text
        ("192.0.2.10", 443),  # documentation range
        ("198.18.0.1", 443),  # benchmarking range
        ("240.0.0.1", 443),  # reserved
        ("100.64.0.1", 443),  # shared carrier NAT
        ("::7f00:1", 443),  # IPv4-compatible loopback
        ("2001:db8::10", 443),  # documentation range
    ],
)
@pytest.mark.asyncio
async def test_crafted_dns_answers_never_get_a_connection(wire, sockaddr):
    answers, connected, _ = wire
    answers["public.test"] = [sockaddr]
    async with public_http.public_http_client() as client:
        with pytest.raises(public_http.UnsafeURLError):
            await client.get("https://public.test/")
    assert connected == []


@pytest.mark.parametrize("url", ["https://public.test:0/", "http://public.test:65536/"])
@pytest.mark.asyncio
async def test_a_port_out_of_range_is_refused_before_dns(wire, url):
    _, connected, resolved = wire
    async with public_http.public_http_client() as client:
        with pytest.raises(public_http.UnsafeURLError, match="Invalid website port"):
            await client.get(url)
    assert (connected, resolved) == ([], [])


@pytest.mark.asyncio
async def test_dns_that_fails_outright_is_a_connect_error(wire):
    answers, connected, _ = wire
    answers["public.test"] = socket.gaierror(socket.EAI_NONAME, "unknown host")
    async with public_http.public_http_client() as client:
        with pytest.raises(httpx.ConnectError, match="DNS resolution failed"):
            await client.get("https://public.test/")
    assert connected == []


@pytest.mark.asyncio
async def test_when_every_address_refuses_the_last_error_is_raised(wire, monkeypatch):
    answers, connected, _ = wire
    answers["public.test"] = [("2606:4700:4700::1111", 443, 0, 0), ("93.184.215.14", 443)]

    def refuse(request):
        connected.append(request)
        raise httpx.ConnectError(f"refused by {request.url.host}", request=request)

    monkeypatch.setattr(
        public_http.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(refuse)
    )
    async with public_http.public_http_client() as client:
        with pytest.raises(httpx.ConnectError, match=r"refused by 2606:4700:4700::1111"):
            await client.get("https://public.test/")
    assert [r.url.host for r in connected] == ["93.184.215.14", "2606:4700:4700::1111"]


@pytest.mark.asyncio
async def test_a_repeated_address_is_tried_once(wire, monkeypatch):
    answers, connected, _ = wire
    answers["public.test"] = [("93.184.215.14", 443)] * 3

    def refuse(request):
        connected.append(request)
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(
        public_http.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(refuse)
    )
    async with public_http.public_http_client() as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://public.test/")
    assert len(connected) == 1
