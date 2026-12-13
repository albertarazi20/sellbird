"""Scout's HTTP layer and web-search engines, against a fake internet.

Each engine gets the request it should build, a parsed success, and the
failures that must hand the query to the next engine (empty page, throttle,
server error, malformed JSON, bot challenge). No real network, no real sleeps.
"""

import json
from urllib.parse import quote_plus

import httpx
import pytest

import sellbird.agents.scout as scout_mod
from sellbird.config import EnvConfig
from tests.helpers.backend_scraping import Web, html, js, make_scout
from tests.helpers.system import no_real_sleep

QUERY = '"roofing contractor" "Northvale, NC" company'
SERPER = "https://google.serper.dev/search"
TINYFISH = f"https://api.search.tinyfish.ai?query={quote_plus(QUERY)}"
DDG = f"https://html.duckduckgo.com/html/?q={quote_plus(QUERY)}"
BING = f"https://www.bing.com/search?q={quote_plus(QUERY)}&count=20"
GOOGLE = f"https://www.google.com/search?q={quote_plus(QUERY)}&num=20"
SITE = "https://fenwrightroofing.test/"

CLOUDFLARE = (
    "<html><head><title>Just a moment...</title></head>"
    "<body>Checking your browser before accessing the site.</body></html>"
)
EMPTY_RESULTS = "<html><body><div id='links'></div></body></html>"
DDG_PAGE = """
<div class="result">
  <a class="result__a"
     href="//duckduckgo.com/l/?uddg=https%3A%2F%2Ffenwrightroofing.test%2F&amp;rut=a1">Fenwright</a>
  <a class="result__snippet">Family roofer serving Northvale since 1998.</a>
</div>
<div class="result">
  <a class="result__a" href="https://harlowroofing.example/">Harlow Roofing</a>
  <div class="result__snippet">Harlow Roofing, storm repair.</div>
</div>
<div class="result"><a class="result__a" href="/y.js?ad_domain=ads.example">Sponsored</a></div>
<div class="result"><span>no link at all</span></div>
"""
BING_PAGE = """
<ol id="b_results">
  <li class="b_algo"><h2><a href="https://quillanroofing.example/">Quillan</a></h2>
    <div class="b_caption"><p>Quillan Roofing, Northvale.</p></div></li>
  <li class="b_algo"><h2><a href="javascript:void(0)">bad</a></h2></li>
  <li class="b_algo"><p>no heading link</p></li>
</ol>
"""
GOOGLE_PAGE = """
<div class="g"><a href="https://ostrandroofing.example/">Ostrand</a>
  <div class="VwiC3b">Ostrand Roofing and gutters.</div></div>
<div class="g"><a href="/url?q=relative">relative</a></div>
"""


@pytest.fixture
def web(monkeypatch):
    """The Scout's real public_http client, answered by a fake internet."""
    return Web().wire(monkeypatch)


@pytest.fixture
def sleeps(monkeypatch):
    return no_real_sleep(monkeypatch)


def scout(**env):
    return make_scout(None, env=EnvConfig(**env))


# ── _fetch: retries, backoff, challenges, headers ──


@pytest.mark.asyncio
async def test_fetch_retries_throttle_and_server_errors_with_growing_backoff(web, sleeps):
    web.add(SITE, html("slow down", 429), html("busy", 503), html("<p>home</p>"))
    resp = await scout()._fetch(SITE)
    assert resp is not None and resp.text == "<p>home</p>"
    assert web.requested(SITE) == 3
    assert len(sleeps) == 2
    assert 1.5 <= sleeps[0] <= 2.5, "first backoff is BACKOFF_BASE plus up to 1s jitter"
    assert 3.0 <= sleeps[1] <= 4.0, "second backoff doubles"


@pytest.mark.asyncio
async def test_fetch_gives_up_after_the_last_attempt_without_a_trailing_sleep(web, sleeps):
    web.add(SITE, html("bad gateway", 502))
    assert await scout()._fetch(SITE) is None
    assert web.requested(SITE) == scout_mod.MAX_RETRIES
    assert len(sleeps) == scout_mod.MAX_RETRIES - 1


@pytest.mark.parametrize("status", [401, 404, 410])
@pytest.mark.asyncio
async def test_fetch_does_not_retry_a_client_error(web, sleeps, status):
    web.add(SITE, html("nope", status))
    assert await scout()._fetch(SITE) is None
    assert web.requested(SITE) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_a_bot_challenge_stops_at_once_and_marks_the_host(web, sleeps):
    web.add(SITE, html(CLOUDFLARE, 403))
    s = scout()
    assert await s._fetch(SITE) is None
    assert web.requested(SITE) == 1, "a challenge won't clear on retry"
    assert sleeps == []
    assert s.challenged("fenwrightroofing.test")
    assert s.challenged("https://www.fenwrightroofing.test/about")
    assert not s.challenged("harlowroofing.example")


@pytest.mark.asyncio
async def test_a_challenge_served_as_200_is_still_a_challenge(web, sleeps):
    web.add(SITE, html(CLOUDFLARE, 200))
    s = scout()
    assert await s._fetch(SITE) is None
    assert s.challenged("fenwrightroofing.test")


@pytest.mark.asyncio
async def test_a_transport_error_is_retried(web, sleeps):
    web.add(SITE, httpx.ConnectError("connection refused"), html("<p>up again</p>"))
    resp = await scout()._fetch(SITE)
    assert resp is not None and resp.text == "<p>up again</p>"
    assert web.requested(SITE) == 2
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_an_unexpected_error_returns_none_without_retrying(web, sleeps):
    web.add(SITE, RuntimeError("parser exploded"))
    assert await scout()._fetch(SITE) is None
    assert web.requested(SITE) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_every_request_carries_a_browser_user_agent_and_the_extra_headers(web, sleeps):
    web.add(SERPER, js({"organic": []}))
    await scout()._fetch(
        SERPER, method="POST", json_body={"q": "x"}, headers={"X-API-KEY": "test-key"}
    )
    (req,) = web.requests
    assert req.method == "POST"
    assert req.headers["User-Agent"] in scout_mod.USER_AGENTS
    assert req.headers["Accept-Language"].startswith("en-US")
    assert req.headers["X-API-KEY"] == "test-key"
    assert json.loads(req.content) == {"q": "x"}


# ── Serper ──


@pytest.mark.asyncio
async def test_serper_builds_its_request_and_parses_organic_results(web, sleeps):
    web.add(
        SERPER,
        js(
            {
                "organic": [
                    {"link": SITE, "snippet": "Family roofer in Northvale."},
                    {"link": "https://fenwrightroofing.test#reviews", "snippet": "same site"},
                    {"snippet": "an item with no link"},
                    "not an object",
                    {"link": "https://harlowroofing.example/", "snippet": None},
                ]
            }
        ),
    )
    results = await scout(serper_api_key="test-serper-key")._web_search(QUERY)
    assert results == [
        (SITE, "Family roofer in Northvale."),
        ("https://harlowroofing.example/", ""),
    ]
    (req,) = web.requests
    assert req.method == "POST"
    assert req.headers["X-API-KEY"] == "test-serper-key"
    assert json.loads(req.content) == {"q": QUERY, "num": scout_mod.SERPER_MAX_NUM}


@pytest.mark.parametrize(
    "broken",
    [
        html("<html>not json</html>"),
        js(["a", "list"]),
        js({"organic": "a string"}),
        js({"organic": []}),
        js({"message": "Unauthorized"}, status=401),
    ],
    ids=["not-json", "json-list", "organic-not-a-list", "no-results", "unauthorized"],
)
@pytest.mark.asyncio
async def test_a_broken_serper_answer_falls_through_to_tinyfish(web, sleeps, broken):
    web.add(SERPER, broken)
    web.add(TINYFISH, js({"results": [{"url": SITE, "snippet": "From TinyFish."}]}))
    results = await scout(
        serper_api_key="test-serper-key", tinyfish_api_key="test-tf-key"
    )._web_search(QUERY)
    assert results == [(SITE, "From TinyFish.")]
    assert [r.url.host for r in web.requests][-1] == "api.search.tinyfish.ai"
    assert "html.duckduckgo.com" not in web.hosts()


@pytest.mark.asyncio
async def test_a_failing_serper_is_retried_once_then_duckduckgo_answers(web, sleeps):
    web.add(SERPER, js({"error": "down"}, status=500))
    web.add(DDG, DDG_PAGE)
    results = await scout(serper_api_key="test-serper-key")._web_search(QUERY)
    assert results[0][0] == SITE
    assert web.requested(SERPER) == 2, "Serper is fetched with retries=2"
    assert [r.url.host for r in web.requests] == [
        "google.serper.dev",
        "google.serper.dev",
        "html.duckduckgo.com",
    ]


# ── TinyFish ──


@pytest.mark.asyncio
async def test_tinyfish_builds_its_request_and_parses_results(web, sleeps):
    web.add(
        TINYFISH,
        js(
            {
                "results": [
                    {"url": SITE, "snippet": "Roofing."},
                    {"title": "no url"},
                    7,
                    {"url": "https://harlowroofing.example/"},
                ]
            }
        ),
    )
    results = await scout(tinyfish_api_key="test-tf-key")._web_search(QUERY)
    assert results == [(SITE, "Roofing."), ("https://harlowroofing.example/", "")]
    (req,) = web.requests
    assert req.method == "GET"
    assert req.headers["X-API-Key"] == "test-tf-key"
    assert req.headers["Accept"] == "application/json"
    assert req.url.params["query"] == QUERY


@pytest.mark.asyncio
async def test_tinyfish_non_json_falls_back_to_duckduckgo(web, sleeps):
    web.add(TINYFISH, html("<html>maintenance</html>"))
    web.add(DDG, DDG_PAGE)
    results = await scout(tinyfish_api_key="test-tf-key")._web_search(QUERY)
    assert results[0] == (SITE, "Family roofer serving Northvale since 1998.")


# ── Free engines: DuckDuckGo → Bing → Google ──


@pytest.mark.asyncio
async def test_duckduckgo_unwraps_redirect_links_and_skips_links_that_are_not_sites(web, sleeps):
    web.add(DDG, DDG_PAGE)
    results = await scout()._web_search(QUERY)
    assert results == [
        (SITE, "Family roofer serving Northvale since 1998."),
        ("https://harlowroofing.example/", "Harlow Roofing, storm repair."),
    ]
    assert web.hosts() == {"html.duckduckgo.com"}


@pytest.mark.asyncio
async def test_bing_answers_when_duckduckgo_finds_nothing(web, sleeps):
    web.add(DDG, EMPTY_RESULTS)
    web.add(BING, BING_PAGE)
    results = await scout()._web_search(QUERY)
    assert results == [("https://quillanroofing.example/", "Quillan Roofing, Northvale.")]
    assert [r.url.host for r in web.requests] == ["html.duckduckgo.com", "www.bing.com"]


@pytest.mark.asyncio
async def test_a_challenged_duckduckgo_hands_over_to_bing(web, sleeps):
    web.add(DDG, html(CLOUDFLARE, 403))
    web.add(BING, BING_PAGE)
    results = await scout()._web_search(QUERY)
    assert results[0][0] == "https://quillanroofing.example/"
    assert web.requested(DDG) == 1


@pytest.mark.asyncio
async def test_google_is_the_last_resort(web, sleeps):
    web.add(DDG, EMPTY_RESULTS)
    web.add(BING, EMPTY_RESULTS)
    web.add(GOOGLE, GOOGLE_PAGE)
    results = await scout()._web_search(QUERY)
    assert results == [("https://ostrandroofing.example/", "Ostrand Roofing and gutters.")]


@pytest.mark.asyncio
async def test_when_every_engine_fails_the_search_is_empty_and_google_is_tried_once(web, sleeps):
    web.add(DDG, html("busy", 503))
    web.add(BING, html("slow down", 429))
    web.add(GOOGLE, html("slow down", 429))
    assert await scout()._web_search(QUERY) == []
    assert web.requested(DDG) == 3
    assert web.requested(BING) == 3
    assert web.requested(GOOGLE) == 1, "Google throttles hard: one quick try"


# ── Per-cycle query budget ──


@pytest.mark.asyncio
async def test_the_query_budget_caps_searches_per_cycle_and_spaces_them_out(web, sleeps):
    queries = [f"roofer {n}" for n in range(scout_mod.MAX_QUERIES_PER_CYCLE + 1)]
    for q in queries:
        web.add(f"https://html.duckduckgo.com/html/?q={quote_plus(q)}", DDG_PAGE)
    s = scout()
    answered = [await s._web_search(q) for q in queries]
    assert all(answered[: scout_mod.MAX_QUERIES_PER_CYCLE])
    assert answered[-1] == [], "the query over budget is not sent"
    assert len(web.requests) == scout_mod.MAX_QUERIES_PER_CYCLE
    assert len(sleeps) == scout_mod.MAX_QUERIES_PER_CYCLE - 1, "no pause before the first"
    assert all(scout_mod.SEARCH_DELAY[0] <= d <= scout_mod.SEARCH_DELAY[1] for d in sleeps)


def test_results_are_deduplicated_ignoring_fragments_and_trailing_slashes():
    s = scout()
    got = s._dedupe_results(
        [
            (SITE, "a"),
            ("https://fenwrightroofing.test", "b"),
            ("https://fenwrightroofing.test/#top", "c"),
            ("", "no url"),
            ("https://harlowroofing.example/", "d"),
        ]
    )
    assert got == [(SITE, "a"), ("https://harlowroofing.example/", "d")]
