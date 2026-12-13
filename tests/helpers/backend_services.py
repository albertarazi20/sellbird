"""Shared set-up for tests/test_backend_services*.py: the outside services
Sellbird talks to (verifiers, search APIs, DNS, a mail server) stood in for.
The database is read back with plain SQL (tests/helpers/db.py).

Nothing here reaches the network. ``patch_http`` answers every
``httpx.AsyncClient`` from a handler, ``FakeResolver`` answers dnspython, and
``FakeMailServer`` answers the real aiosmtplib client below its wire. Every
name, address and domain is made up (example.com / .example / .test)."""

from __future__ import annotations

import aiosmtplib
import dns.exception
import dns.rdata
import dns.rdataclass
import dns.rdatatype
import dns.resolver
import httpx
from aiosmtplib import SMTPResponse

# ── HTTP ──


class Web:
    """A stand-in for the internet: records every request and answers it
    with ``handler(request)``, which returns an httpx.Response or raises
    (httpx.ReadTimeout and friends, as a real transport would)."""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []
        self.client_kwargs: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)

    def client(self, **kwargs) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self), **kwargs)


def patch_http(monkeypatch, module, handler) -> Web:
    """Every httpx.AsyncClient ``module`` opens answers from ``handler``.
    The client keeps every other setting the code gave it (timeout,
    headers, redirects), and those settings are recorded."""
    web = Web(handler)
    real = httpx.AsyncClient

    def client(*args, **kwargs):
        web.client_kwargs.append(dict(kwargs))
        kwargs.pop("transport", None)
        return real(*args, transport=httpx.MockTransport(web), **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", client)
    return web


def json_response(body, status: int = 200, **headers) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers or None)


def text_response(text: str, status: int = 200, content_type: str = "text/html"):
    return httpx.Response(status, text=text, headers={"content-type": content_type})


# ── DNS ──


def mx(*records: tuple[int, str]) -> list:
    """MX answers, as dnspython returns them: (preference, exchange)."""
    return [
        dns.rdata.from_text(dns.rdataclass.IN, dns.rdatatype.MX, f"{pref} {host}")
        for pref, host in records
    ]


def txt(*values: str) -> list:
    """TXT answers. A value longer than 255 bytes is split into strings, as
    DNS does, so the code has to join them."""
    out = []
    for value in values:
        chunks = [value[i : i + 255] for i in range(0, len(value), 255)] or [""]
        quoted = " ".join('"' + c.replace('"', '\\"') + '"' for c in chunks)
        out.append(dns.rdata.from_text(dns.rdataclass.IN, dns.rdatatype.TXT, quoted))
    return out


def a(*addresses: str) -> list:
    return [dns.rdata.from_text(dns.rdataclass.IN, dns.rdatatype.A, ip) for ip in addresses]


class FakeResolver:
    """``dns.resolver.resolve`` answering from a table of (name, type) ->
    records or an exception. A name not in the table does not exist."""

    def __init__(self, answers: dict | None = None):
        self.answers = dict(answers or {})
        self.calls: list[tuple[str, str, dict]] = []

    def resolve(self, name, rtype, *args, **kwargs):
        name = str(name).rstrip(".").lower()
        self.calls.append((name, rtype, kwargs))
        found = self.answers.get((name, rtype))
        if isinstance(found, BaseException) or (
            isinstance(found, type) and issubclass(found, BaseException)
        ):
            raise found
        if found is None:
            raise dns.resolver.NXDOMAIN()
        return list(found)


DNS_TIMEOUT = dns.exception.Timeout
NO_ANSWER = dns.resolver.NoAnswer
NO_NAMESERVERS = dns.resolver.NoNameservers


# ── A mail server, under the real aiosmtplib client ──


class FakeMailServer:
    """What a mail server answers, spoken under the real aiosmtplib client:
    its own ehlo/mail/rcpt logic runs (including raising on a refusal), only
    the wire is replaced. RCPT for an address in ``answers`` gets that code,
    anything else ``default``. ``connect_error`` is raised on connect, as a
    blocked port 25 would."""

    def __init__(self, answers=None, default: int = 250, connect_error=None):
        self.answers = {k.lower(): v for k, v in (answers or {}).items()}
        self.default = default
        self.connect_error = connect_error
        self.sessions: list[tuple[str, int, float]] = []
        self.commands: list[str] = []
        self.quits = 0

    def client_class(self):
        server = self

        class _SMTP(aiosmtplib.SMTP):
            async def connect(self, **kwargs):
                server.sessions.append((self.hostname, self.port, self.timeout))
                if server.connect_error is not None:
                    raise server.connect_error
                self.local_hostname = "sellbird.example.test"
                return SMTPResponse(220, "ready")

            async def execute_command(self, *args, timeout=None):
                line = b" ".join(args).decode()
                server.commands.append(line)
                if args[0] == b"RCPT":
                    address = args[1].decode()[len("TO:<") : -1].lower()
                    code = server.answers.get(address, server.default)
                    return SMTPResponse(code, "recipient answer")
                return SMTPResponse(250, "ok")

            async def quit(self, **kwargs):
                server.quits += 1
                if server.connect_error is not None:
                    raise aiosmtplib.SMTPServerDisconnected("not connected")
                return SMTPResponse(221, "bye")

        return _SMTP


def patch_smtp(monkeypatch, module, server: FakeMailServer) -> FakeMailServer:
    monkeypatch.setattr(module.aiosmtplib, "SMTP", server.client_class())
    return server


class Env:
    """The verifier keys find_email reads off its ``env`` argument."""

    def __init__(self, reoon: str = "", zerobounce: str = ""):
        self.reoon_api_key = reoon
        self.zerobounce_api_key = zerobounce
