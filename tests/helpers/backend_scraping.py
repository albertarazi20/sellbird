"""Fakes for the backend scraping tests (tests/test_backend_scraping_*.py).

A fake internet (``Web``) that answers by URL and records every request, a
fake Brain and a Scout builder with a small fictional ICP. A test proves what
was really stored by reading the SQLite file (tests/helpers/db.py). Every site
and address here is invented.
"""

import asyncio
import socket
from types import SimpleNamespace

import httpx

from sellbird import public_http
from sellbird.agents.scout import Scout
from sellbird.config import ComplianceConfig, EnvConfig
from sellbird.signals import SIGNAL_CATALOG, seed_signal_catalog

REAL_ASYNC_CLIENT = httpx.AsyncClient
# What every wired host resolves to: a public address, so the SSRF check
# passes it, and never dialled (the socket transport is a MockTransport).
PUBLIC_IP = "93.184.215.14"


async def confirm_signals(state, codes=None) -> None:
    """Seed the signal vocabulary and confirm ``codes`` (all when None)."""
    await seed_signal_catalog(state)
    for code in codes if codes is not None else [s["code"] for s in SIGNAL_CATALOG]:
        await state.set_signal_status(code, "confirmed")


def html(body: str, status: int = 200, headers: dict | None = None) -> httpx.Response:
    hdrs = {"content-type": "text/html; charset=utf-8", **(headers or {})}
    return httpx.Response(status, headers=hdrs, text=body)


def js(data, status: int = 200, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, headers=headers or {}, json=data)


class Web:
    """A fake internet. ``add(url, *answers)`` queues answers for a URL
    (a URL ending in ``*`` matches by prefix); the last one repeats. An
    answer is an httpx.Response, a plain string
    (a 200 HTML page), a dict or list (a 200 JSON body), an exception to
    raise, or a callable taking the request. Unknown URLs get a 404.
    """

    def __init__(self):
        self.routes: dict[str, list] = {}
        self.requests: list[httpx.Request] = []

    def add(self, url: str, *answers) -> "Web":
        self.routes[url] = list(answers)
        return self

    @staticmethod
    def _key(url: str) -> str:
        return url.rstrip("/")

    def _lookup(self, url: str):
        if url in self.routes:
            return self.routes[url]
        for known, answers in self.routes.items():
            if self._key(known) == self._key(url):
                return answers
        for known, answers in self.routes.items():
            if known.endswith("*") and url.startswith(known[:-1]):
                return answers
        return None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answers = self._lookup(str(request.url))
        if not answers:
            return httpx.Response(404, text="")
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer) and not isinstance(answer, httpx.Response):
            return answer(request)
        if isinstance(answer, httpx.Response):
            # A fresh copy each time: the same answer may be served twice.
            return httpx.Response(
                answer.status_code, headers=answer.headers, content=answer.content
            )
        if isinstance(answer, (dict, list)):
            return httpx.Response(200, json=answer)
        return html(str(answer))

    def wire(self, monkeypatch) -> "Web":
        """Answer sellbird.public_http's real client from here. Only DNS and
        the socket transport are replaced (as tests/test_public_http.py's
        ``wire`` does), so its checks all still run: public addresses only,
        the never-read hosts, ports, credentials in a URL. A refused URL never
        reaches this Web, so it is never in ``requests``."""

        async def resolve(loop, host, port, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (PUBLIC_IP, port))]

        monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)
        monkeypatch.setattr(
            public_http.httpx,
            "AsyncHTTPTransport",
            lambda **kwargs: httpx.MockTransport(self._from_wire),
        )
        return self

    def _from_wire(self, request: httpx.Request) -> httpx.Response:
        """The transport dials the checked address with the host in SNI and
        the Host header; answer (and record) by the URL that was asked for."""
        asked = request.url.copy_with(host=request.extensions["sni_hostname"])
        return self.handler(
            httpx.Request(
                request.method,
                asked,
                headers=request.headers,
                content=request.content,
                extensions=request.extensions,
            )
        )

    def public_client(self, **kwargs) -> httpx.AsyncClient:
        """sellbird.public_http's own client, answered here (call ``wire`` first)."""
        return public_http.public_http_client(**kwargs)

    def client(self, *args, **kwargs) -> httpx.AsyncClient:
        """A plain client answered here, for code that calls an API with its
        own httpx client rather than public_http's."""
        return REAL_ASYNC_CLIENT(
            transport=httpx.MockTransport(self.handler),
            follow_redirects=True,
            timeout=kwargs.get("timeout"),
            headers=kwargs.get("headers"),
        )

    def client_class(self):
        """An AsyncClient subclass routed here, for code that builds its own
        ``httpx.AsyncClient(...)``."""
        web = self

        class Routed(REAL_ASYNC_CLIENT):
            def __init__(self, *args, **kwargs):
                kwargs["transport"] = httpx.MockTransport(web.handler)
                super().__init__(*args, **kwargs)

        return Routed

    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]

    def hosts(self) -> set[str]:
        return {r.url.host for r in self.requests}

    def requested(self, url: str) -> int:
        return sum(1 for r in self.requests if self._key(str(r.url)) == self._key(url))


class FakeBrain:
    """Brain stand-in: records prompts, answers think_json with ``reply``."""

    def __init__(self, reply=None, error: Exception | None = None):
        self.reply = reply
        self.error = error
        self.calls: list[tuple[str, dict]] = []

    def load_skills_for_agent(self, name: str) -> str:
        return ""

    async def think_json(self, prompt: str, **kwargs):
        self.calls.append((prompt, kwargs))
        if self.error is not None:
            raise self.error
        return self.reply(prompt) if callable(self.reply) else self.reply


def scout_config(
    titles=("Owner",),
    industries=("roofing contractor",),
    geography=("Northvale, NC",),
    company_size="",
    hiring_signals=(),
    linkedin=False,
    do_not_contact=(),
):
    return SimpleNamespace(
        icp=SimpleNamespace(
            titles=list(titles),
            industries=list(industries),
            geography=list(geography),
            company_size=company_size,
            hiring_signals=list(hiring_signals),
        ),
        channels=SimpleNamespace(linkedin=SimpleNamespace(enabled=linkedin)),
        product=SimpleNamespace(description="Websites for roofing contractors"),
        compliance=ComplianceConfig(do_not_contact=list(do_not_contact)),
    )


def make_scout(state, *, config=None, env=None, brain=None) -> Scout:
    return Scout(
        brain=brain or FakeBrain(reply=[]),
        state=state,
        config=config or scout_config(),
        env=env or EnvConfig(),
    )
