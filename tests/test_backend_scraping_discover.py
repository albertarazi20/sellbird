"""DISCOVER, the one stage that spends money: cost discipline mid-run, what a
run writes to the database, and the provider adapters' edge cases that the
main discover tests leave open. Every call goes to a fake internet; every
database assertion reads the SQLite file.
"""

import base64
import json
from types import SimpleNamespace

import httpx
import pytest

import sellbird.config as cfg
from sellbird.collectors import discover as D
from sellbird.config import EnvConfig
from sellbird.models.company import Company
from tests.helpers.backend_scraping import Web, confirm_signals, html, js
from tests.helpers.db import rows
from tests.helpers.system import no_real_sleep

SITE = "https://fenwrightroofing.test/"
QUERY = D.DiscoveryQuery(term="roofing contractor", location="Northvale, NC")
CONFIG = SimpleNamespace()  # no compliance section: the defaults apply
DFS_ENV = {"dataforseo_login": "test-login", "dataforseo_password": "test-password"}


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    return no_real_sleep(monkeypatch)


@pytest.fixture
def env(monkeypatch):
    """run_discovery reads .env through load_env(); never the real one."""
    keys: dict = {}
    monkeypatch.setattr(cfg, "load_env", lambda: EnvConfig(**keys))
    return keys


@pytest.fixture
def web(monkeypatch):
    """Routes every httpx.AsyncClient discover builds to a fake internet."""
    fake = Web()
    monkeypatch.setattr(D.httpx, "AsyncClient", fake.client_class())
    return fake


class Scripted(D.DiscoveryProvider):
    """A provider that answers from a script and charges a set price."""

    label = "Scripted"

    def __init__(self, batches, *, cost=0.0, estimate=0.0, key="scripted", rank_codes=()):
        self.key = key
        self.batches = list(batches)
        self.cost = cost
        self.projected = estimate
        self.rank_codes = rank_codes
        self.calls: list[D.DiscoveryQuery] = []
        self.on_fetch = None

    def estimate(self, queries):
        return self.projected

    async def fetch(self, client, env, query):
        self.calls.append(query)
        self.last_cost = self.cost
        batch = self.batches.pop(0) if self.batches else []
        if self.on_fetch is not None:
            await self.on_fetch(len(self.calls))
        return batch


def register(monkeypatch, provider):
    monkeypatch.setitem(D.PROVIDERS, provider.key, provider)
    return provider


def biz(domain, **kw):
    return D.Business(
        name=kw.pop("name", domain.split(".")[0].title()),
        domain=domain,
        website=f"https://{domain}/" if domain else "",
        source_url=kw.pop("source_url", f"https://{domain}/" if domain else ""),
        provider="scripted",
        **kw,
    )


def queries(n):
    return [D.DiscoveryQuery(term="roofing contractor", location=f"Town {i}") for i in range(n)]


def obs(state, code=None):
    if code is None:
        return rows(state, "SELECT * FROM observations ORDER BY observed_at")
    return rows(state, "SELECT * FROM observations WHERE signal_code = ?", (code,))


# ── A real adapter, end to end, into the database ──


TINYFISH_ANSWER = {
    "results": [
        {"url": SITE, "title": "Fenwright Roofing | Northvale Roofers"},
        {"url": "https://roofguide.example/best", "title": "10 Best Roofers in Northvale, NC"},
        {"url": "", "title": "no address"},
    ]
}


@pytest.mark.asyncio
async def test_a_tinyfish_run_stores_the_company_and_its_provenance(state, env, web, monkeypatch):
    await confirm_signals(state)
    env["tinyfish_api_key"] = "test-tf-key"
    register(monkeypatch, D.TinyFish())
    web.add(f"{D.TinyFish.ENDPOINT}*", js(TINYFISH_ANSWER))

    report = await D.run_discovery(state, CONFIG, "tinyfish", [QUERY], max_spend=0.0)

    assert (report.new_companies, report.junk, report.stopped) == (1, 1, "")
    (req,) = web.requests
    assert req.headers["X-API-Key"] == "test-tf-key"
    assert dict(req.url.params) == {"query": "roofing contractor Northvale, NC", "page": "0"}

    (company,) = rows(state, "SELECT * FROM companies")
    assert company["domain"] == "fenwrightroofing.test"
    assert company["name"] == "Fenwright Roofing"
    assert company["source"] == "discover:tinyfish"
    assert company["source_url"] == SITE
    assert company["industry"] == "roofing contractor"
    assert company["location"] == "Northvale, NC"

    (run,) = rows(state, "SELECT * FROM runs")
    assert (run["stage"], run["provider"], run["status"]) == ("discover", "tinyfish", "completed")
    assert run["records"] == 1 and run["cost_usd"] == 0.0 and run["ended_at"]
    assert json.loads(run["params_json"]) == {"queries": 1, "estimate": 0.0}

    (found,) = obs(state)
    assert found["signal_code"] == "FOUND_IN_SERP", "TinyFish's order is not a Google rank"
    assert found["company_id"] == company["id"]
    assert found["collector"] == "discover"
    assert found["value_text"] == "tinyfish"
    assert found["confidence"] == 1.0
    assert found["evidence_url"] == SITE
    assert found["run_id"] == run["id"]


@pytest.mark.asyncio
async def test_a_second_run_knows_the_company_and_adds_a_reading_not_a_row(
    state, env, web, monkeypatch
):
    await confirm_signals(state)
    env["tinyfish_api_key"] = "test-tf-key"
    register(monkeypatch, D.TinyFish())
    web.add(f"{D.TinyFish.ENDPOINT}*", js(TINYFISH_ANSWER))
    await D.run_discovery(state, CONFIG, "tinyfish", [QUERY])
    report = await D.run_discovery(state, CONFIG, "tinyfish", [QUERY])
    assert (report.new_companies, report.known_companies) == (0, 1)
    assert len(rows(state, "SELECT * FROM companies")) == 1
    assert len(obs(state, "FOUND_IN_SERP")) == 2, "re-observing is a time series"
    assert len({r["run_id"] for r in obs(state)}) == 2


# ── Cost discipline while running ──


@pytest.mark.asyncio
async def test_the_kill_switch_flipped_mid_run_stops_before_the_next_query(
    state, env, web, monkeypatch
):
    await confirm_signals(state)
    provider = register(
        monkeypatch,
        Scripted([[biz("fenwrightroofing.test")], [biz("harlowroofing.example")]]),
    )

    async def pause_after_first(call):
        if call == 1:
            await state.set_setting("discovery_paused", "stopped from the dashboard")

    provider.on_fetch = pause_after_first
    report = await D.run_discovery(state, CONFIG, "scripted", queries(3))

    assert report.stopped == "paused"
    assert len(provider.calls) == 1
    assert [c["domain"] for c in rows(state, "SELECT domain FROM companies")] == [
        "fenwrightroofing.test"
    ]
    assert obs(state, "FOUND_IN_SERP"), "the batch before the pause was flushed"
    (run,) = rows(state, "SELECT * FROM runs")
    assert run["status"] == "completed" and run["records"] == 1


@pytest.mark.asyncio
async def test_max_spend_is_a_hard_cap(state, env, web, monkeypatch):
    """cli: --max-spend is the "Hard cap in dollars". Reaching it exactly
    must not buy one more query."""
    await confirm_signals(state)
    provider = register(
        monkeypatch,
        Scripted([[biz(f"roofer{i}.example")] for i in range(6)], cost=1.0, estimate=0.0),
    )
    report = await D.run_discovery(state, CONFIG, "scripted", queries(6), max_spend=3.0)
    assert report.stopped == "budget reached"
    assert len(provider.calls) == 3
    assert report.actual_cost <= 3.0
    (run,) = rows(state, "SELECT * FROM runs")
    assert run["cost_usd"] <= 3.0


@pytest.mark.asyncio
async def test_a_crash_mid_run_keeps_the_batches_already_flushed(state, env, web, monkeypatch):
    await confirm_signals(state)
    register(
        monkeypatch,
        Scripted([[biz("fenwrightroofing.test")], [biz("harlowroofing.example")]]),
    )
    real_add = state.add_observations
    calls = {"n": 0}

    async def flaky(batch, run_id=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return await real_add(batch, run_id=run_id)

    monkeypatch.setattr(state, "add_observations", flaky)
    report = await D.run_discovery(state, CONFIG, "scripted", queries(2))

    assert "disk full" in report.errors
    (run,) = rows(state, "SELECT * FROM runs")
    assert run["status"] == "failed" and run["error"] == "disk full" and run["ended_at"]
    first = rows(state, "SELECT id FROM companies WHERE domain = 'fenwrightroofing.test'")[0]
    assert {r["company_id"] for r in obs(state)} == {first["id"]}


@pytest.mark.asyncio
async def test_a_failing_query_is_reported_and_the_next_one_still_runs(
    state, env, web, monkeypatch
):
    await confirm_signals(state)
    provider = register(
        monkeypatch, Scripted([[biz("lost.example")], [biz("harlowroofing.example")]])
    )

    async def fail_first(call):
        if call == 1:
            raise RuntimeError("provider timed out")

    provider.on_fetch = fail_first
    report = await D.run_discovery(state, CONFIG, "scripted", queries(2))
    assert report.errors == ["roofing contractor Town 0: provider timed out"]
    assert (report.queries_ran, report.queries_succeeded, report.new_companies) == (2, 1, 1)
    assert rows(state, "SELECT domain FROM companies") == [{"domain": "harlowroofing.example"}]


@pytest.mark.asyncio
async def test_openstreetmap_waits_between_queries_for_the_volunteer_servers(
    state, env, web, monkeypatch, sleeps
):
    await confirm_signals(state)
    register(monkeypatch, Scripted([[], [], []], key="osm"))
    await D.run_discovery(state, CONFIG, "osm", queries(3))
    assert sleeps == [D.OpenStreetMap.MIN_INTERVAL] * 2, "none before the first query"


@pytest.mark.asyncio
async def test_a_business_with_no_domain_and_no_id_is_not_stored(state, env, web, monkeypatch):
    await confirm_signals(state)
    register(monkeypatch, Scripted([[biz("", name="Nameless Roofing")]]))
    report = await D.run_discovery(state, CONFIG, "scripted", queries(1))
    assert report.found == 1 and report.new_companies == 0
    assert rows(state, "SELECT * FROM companies") == []


@pytest.mark.asyncio
async def test_a_rank_signal_switched_off_is_not_cleared_by_a_later_run(
    state, env, web, monkeypatch
):
    await confirm_signals(state)
    company_id = await state.add_company(
        Company(name="Fenwright Roofing", domain="fenwrightroofing.test")
    )
    await state.add_observation(
        "SERP_RANK",
        company_id=company_id,
        collector="discover",
        value_num=14,
        value_text="roofing contractor Town 0",
    )
    await state.set_signal_status("SERP_RANK", "rejected")
    register(monkeypatch, Scripted([[]], rank_codes=("SERP_RANK",)))
    await D.run_discovery(state, CONFIG, "scripted", queries(1))
    assert [r["value_num"] for r in obs(state, "SERP_RANK")] == [14]


@pytest.mark.asyncio
async def test_the_yc_preset_never_stores_startup_databases_or_yc_itself(
    state, env, web, monkeypatch
):
    await confirm_signals(state)
    hits = [
        biz(
            "ycombinator.com",
            source_url="https://www.ycombinator.com/companies/example-company-0001",
        ),
        biz("workatastartup.com"),
        biz("crunchbase.com"),
        biz("pitchbook.com"),
        biz("linkedin.com"),
        biz("quillanlabs.example", source_url="https://quillanlabs.example/about"),
    ]
    register(monkeypatch, Scripted([hits]))
    yc = D.DiscoveryQuery(term="backed by Y Combinator", preset="yc")
    report = await D.run_discovery(state, CONFIG, "scripted", [yc])

    assert report.junk == 5
    (company,) = rows(state, "SELECT * FROM companies")
    assert company["domain"] == "quillanlabs.example"
    (backed,) = obs(state, "YC_BACKED")
    assert backed["company_id"] == company["id"]
    assert backed["confidence"] == 0.7, "a search hit, below the site's own claim"
    assert backed["evidence_url"] == "https://quillanlabs.example/about"


# ── Adapter edge cases ──


def client(web):
    return web.client()


@pytest.mark.asyncio
async def test_tinyfish_retries_once_after_a_network_error(sleeps):
    web = Web().add(
        f"{D.TinyFish.ENDPOINT}*",
        httpx.ConnectError("reset"),
        js({"results": [{"url": SITE, "title": "Fenwright Roofing"}]}),
    )
    async with client(web) as c:
        found = await D.TinyFish().fetch(c, {"tinyfish_api_key": "tf"}, QUERY)
    assert [b.domain for b in found] == ["fenwrightroofing.test"]
    assert 1.0 in sleeps


@pytest.mark.asyncio
async def test_tinyfish_unreachable_twice_is_an_error():
    web = Web().add(f"{D.TinyFish.ENDPOINT}*", httpx.ConnectError("no route to host"))
    async with client(web) as c:
        with pytest.raises(RuntimeError, match="TinyFish search unreachable"):
            await D.TinyFish().fetch(c, {"tinyfish_api_key": "tf"}, QUERY)
    assert len(web.requests) == 2


@pytest.mark.parametrize("retry_after, expected", [("soon", 2.0), ("600", 60.0), ("0", 1.0)])
@pytest.mark.asyncio
async def test_tinyfish_honours_retry_after_within_bounds(sleeps, retry_after, expected):
    web = Web().add(
        f"{D.TinyFish.ENDPOINT}*",
        js({}, status=429, headers={"Retry-After": retry_after}),
        js({"results": []}),
    )
    async with client(web) as c:
        assert await D.TinyFish().fetch(c, {"tinyfish_api_key": "tf"}, QUERY) == []
    assert expected in sleeps


@pytest.mark.parametrize(
    "answer, message",
    [
        (js({"error": "Out of credits"}, status=402), "HTTP 402). Out of credits"),
        (html("<html>payment required</html>", 402), "HTTP 402)."),
    ],
)
@pytest.mark.asyncio
async def test_tinyfish_402_stops_the_run_with_whatever_reason_it_gave(answer, message):
    web = Web().add(f"{D.TinyFish.ENDPOINT}*", answer)
    async with client(web) as c:
        with pytest.raises(D.ProviderExhausted) as e:
            await D.TinyFish().fetch(c, {"tinyfish_api_key": "tf"}, QUERY)
    assert str(e.value).endswith(message)


@pytest.mark.asyncio
async def test_tinyfish_non_json_is_an_error_not_an_empty_market():
    web = Web().add(f"{D.TinyFish.ENDPOINT}*", html("<html>gateway</html>"))
    async with client(web) as c:
        with pytest.raises(RuntimeError, match="not JSON"):
            await D.TinyFish().fetch(c, {"tinyfish_api_key": "tf"}, QUERY)


OSM_QUERY = D.DiscoveryQuery(term="roofer", location="Northvale, NC", coordinate="35.1,-80.2,10")


@pytest.mark.asyncio
async def test_overpass_json_that_is_not_an_object_is_an_error():
    web = Web().add("https://*", js(["not", "an", "object"]))
    async with client(web) as c:
        with pytest.raises(RuntimeError, match="unexpected JSON"):
            await D.OpenStreetMap().fetch(c, {}, OSM_QUERY)


@pytest.mark.asyncio
async def test_overpass_places_without_a_name_are_skipped():
    answer = {
        "elements": [
            {"type": "node", "id": 1, "tags": {"craft": "roofer"}},
            {
                "type": "way",
                "id": 2,
                "tags": {"name": "Fenwright Roofing", "website": SITE, "craft": "roofer"},
            },
        ]
    }
    web = Web().add("https://*", js(answer))
    async with client(web) as c:
        (found,) = await D.OpenStreetMap().fetch(c, {}, OSM_QUERY)
    assert (found.name, found.domain, found.external_id) == (
        "Fenwright Roofing",
        "fenwrightroofing.test",
        "osm:way/2",
    )
    assert found.source_url == "https://www.openstreetmap.org/way/2"


@pytest.mark.asyncio
async def test_a_scavio_network_error_never_carries_the_key():
    web = Web().add(f"{D.ScavioProvider.API}*", httpx.ConnectError("refused: test-scavio-key"))
    async with client(web) as c:
        with pytest.raises(RuntimeError) as e:
            await D.ScavioSearch().fetch(c, {"scavio_api_key": "test-scavio-key"}, QUERY)
    assert str(e.value) == "Scavio: request failed; try again later"
    assert e.value.__cause__ is None and e.value.__suppress_context__


@pytest.mark.parametrize(
    "page",
    [
        {"organic_results": [], "pagination": "next"},
        {"organic_results": [{"title": "x", "link": SITE, "position": -3}]},
        {"organic_results": [{"title": "x", "link": SITE, "rating": True}]},
    ],
    ids=["pagination-not-an-object", "negative-position", "boolean-rating"],
)
@pytest.mark.asyncio
async def test_scavio_rejects_a_malformed_first_page(page):
    web = Web().add(f"{D.ScavioProvider.API}*", js(page))
    provider = D.ScavioSearch()
    async with client(web) as c:
        with pytest.raises(RuntimeError, match="Scavio: invalid"):
            await provider.fetch(c, {"scavio_api_key": "k"}, QUERY)
    assert provider.last_cost == D.ScavioProvider.CREDIT_PRICE, "the page was still billed"


@pytest.mark.asyncio
async def test_scavio_results_without_a_title_or_link_are_skipped():
    search = Web().add(
        f"{D.ScavioProvider.API}*",
        js({"organic_results": [{"title": "No link"}, {"title": "Fenwright", "link": SITE}]}),
    )
    async with client(search) as c:
        found = await D.ScavioSearch().fetch(c, {"scavio_api_key": "k"}, QUERY)
    assert [b.domain for b in found] == ["fenwrightroofing.test"]

    maps = Web().add(
        f"{D.ScavioProvider.API}*",
        js({"local_results": [{"website": SITE}, {"title": "Fenwright Roofing", "website": SITE}]}),
    )
    async with client(maps) as c:
        found = await D.ScavioMaps().fetch(c, {"scavio_api_key": "k"}, QUERY)
    assert [b.name for b in found] == ["Fenwright Roofing"]


@pytest.mark.parametrize(
    "coordinate, center",
    [
        ("35.1,-80.2,abc", "@35.1,-80.2,10z"),
        ("35.1,-80.2,inf", "@35.1,-80.2,10z"),
        ("35.1,-80.2,-5", "@35.1,-80.2,10z"),
        ("35.1,-80.2,5", "@35.1,-80.2,13z"),
        ("95.0,-80.2,5", ""),
        ("abc,-80.2", ""),
    ],
)
def test_scavio_map_center_from_a_stored_coordinate(coordinate, center):
    assert D.ScavioMaps.map_center(coordinate) == center


def envelope(items, cost=0.01):
    return {
        "status_code": 20000,
        "cost": cost,
        "tasks": [{"status_code": 20000, "status_message": "Ok.", "result": [{"items": items}]}],
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"status_code": 20000},
        {"status_code": 20000, "tasks": [{"status_code": 20000, "result": []}]},
        {"status_code": 20000, "tasks": [{"status_code": 20000, "result": [None]}]},
    ],
    ids=["no-tasks", "no-result", "empty-result"],
)
def test_a_dataforseo_answer_with_nothing_in_it_is_empty(payload):
    assert D._dfs_items(payload) == []


@pytest.mark.asyncio
async def test_listings_search_by_category_and_place_name_without_coordinates():
    web = Web().add(
        "https://api.dataforseo.com/v3/business_data/business_listings/search/live",
        js(
            envelope(
                [
                    {
                        "title": "Fenwright Roofing",
                        "url": SITE,
                        "phone": "+1 555 0100",
                        "check_url": "https://maps.example/check/1",
                        "cid": "123",
                        "is_claimed": False,
                        "rating": {"value": 4.6, "votes_count": 31},
                        "address_info": {"city": "Northvale", "region": "NC"},
                    }
                ],
                cost=0.01236,
            )
        ),
    )
    provider = D.DataForSEOListings()
    q = D.DiscoveryQuery(term="roofer", location="Northvale, NC", category="roofing_contractor")
    async with client(web) as c:
        (found,) = await provider.fetch(c, DFS_ENV, q)

    (req,) = web.requests
    (payload,) = json.loads(req.content)
    assert payload["categories"] == ["roofing_contractor"] and "title" not in payload
    assert payload["description"] == "Northvale, NC", "no coordinate: the place rides along"
    expected = base64.b64encode(b"test-login:test-password").decode()
    assert req.headers["Authorization"] == f"Basic {expected}"
    assert provider.last_cost == pytest.approx(0.01236)
    assert (found.domain, found.location, found.external_id) == (
        "fenwrightroofing.test",
        "Northvale, NC",
        "dataforseo:cid:123",
    )
    assert found.is_claimed is False and found.source_url == "https://maps.example/check/1"


@pytest.mark.asyncio
async def test_serp_items_without_an_identity_are_dropped():
    web = Web().add(
        "https://api.dataforseo.com/v3/serp/google/organic/live/advanced",
        js(
            envelope(
                [
                    {"type": "organic", "title": "No address", "rank_group": 1},
                    {"type": "local_pack", "title": "Pack, no site, no cid", "rank_group": 1},
                    {"type": "local_pack", "title": "Ad", "is_paid": True, "domain": "ad.example"},
                    {"type": "organic", "domain": "fenwrightroofing.test", "rank_group": 4},
                ]
            )
        ),
    )
    async with client(web) as c:
        (found,) = await D.DataForSEOSerp().fetch(c, DFS_ENV, QUERY)
    assert (found.domain, found.rank, found.local_pack_rank) == ("fenwrightroofing.test", 4, None)


@pytest.mark.asyncio
async def test_maps_results_without_a_site_or_place_id_are_dropped():
    web = Web().add(
        "https://api.dataforseo.com/v3/serp/google/maps/live/advanced",
        js(
            envelope(
                [
                    {"type": "maps_search", "title": "Unidentified", "rank_group": 1},
                    {
                        "type": "maps_search",
                        "title": "Harlow Roofing",
                        "cid": "77",
                        "rank_group": 2,
                    },
                ]
            )
        ),
    )
    async with client(web) as c:
        (found,) = await D.DataForSEOMaps().fetch(c, DFS_ENV, QUERY)
    assert (found.external_id, found.has_website, found.maps_rank) == (
        "dataforseo:cid:77",
        False,
        2,
    )


@pytest.mark.asyncio
async def test_serper_results_without_a_link_are_dropped():
    web = Web().add(
        "https://google.serper.dev/search",
        js({"organic": [{"title": "No link", "position": 1}, {"link": SITE, "position": 2}]}),
    )
    async with client(web) as c:
        (found,) = await D.Serper().fetch(c, {"serper_api_key": "k"}, QUERY)
    assert (found.domain, found.rank) == ("fenwrightroofing.test", 2)
    assert json.loads(web.requests[0].content) == {"q": QUERY.keyword(), "num": 10}


@pytest.mark.parametrize(
    "host, company",
    [
        ("careers.fenwright.test", "fenwright.test"),
        ("jobs.fenwright.test", "fenwright.test"),
        ("fenwright.test", "fenwright.test"),
        ("careers.test", "careers.test"),
        ("jobs.co.zz", "jobs.co.zz"),  # co.zz: a two-level suffix shape, under no real TLD
    ],
)
def test_a_careers_host_resolves_to_the_company_never_a_public_suffix(host, company):
    assert D.company_host(host) == company


# ── Geocoding and the provider menu ──


@pytest.mark.asyncio
async def test_geocoding_an_empty_city_asks_nobody(state, web):
    assert await D.geocode_city(state, "") == ""
    assert web.requests == []


@pytest.mark.asyncio
async def test_a_failed_geocode_is_not_cached_as_a_miss(state, web):
    web.add(f"{D.NOMINATIM}*", js({"error": "busy"}, status=503))
    assert await D.geocode_city(state, "Northvale, NC") == ""
    assert rows(state, "SELECT * FROM settings WHERE key LIKE 'geo:%'") == []
    assert web.requests[0].headers["User-Agent"] == D.GEOCODE_UA


@pytest.mark.asyncio
async def test_a_geocode_hit_is_cached_with_its_own_client(state, web):
    web.add(f"{D.NOMINATIM}*", js([{"lat": "35.12012", "lon": "-80.23021"}]))
    assert await D.geocode_city(state, "Northvale, NC", radius_km=25) == "35.1201,-80.2302,25"
    assert rows(state, "SELECT value FROM settings WHERE key = 'geo:northvale, nc'") == [
        {"value": "35.1201,-80.2302"}
    ]
    assert await D.geocode_city(state, "Northvale, NC") == "35.1201,-80.2302,40"
    assert len(web.requests) == 1


def test_the_provider_menu_reads_dot_env_when_called_bare(env):
    env["serper_api_key"] = "test-serper-key"
    menu = {p["key"]: p for p in D.provider_menu()}
    assert menu["serper"]["configured"] is True
    assert menu["dataforseo_serp"]["configured"] is False
    assert menu["osm"]["configured"] is True and menu["osm"]["needs_key"] is False
