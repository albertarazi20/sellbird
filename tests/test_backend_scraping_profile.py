"""The free PROFILE collector end to end (one fictional site, a real
temporary database), plus the parsing edges of the ATS feeds, the people
finder and tech detection that it relies on.
"""

from datetime import UTC, date, datetime

import httpx
import pytest

from sellbird.collectors import ats
from sellbird.collectors import people as people_mod
from sellbird.collectors import profile as P
from sellbird.integrations.tech_detect import detect_tech
from sellbird.models.company import Company
from tests.helpers.backend_scraping import Web, confirm_signals, html, js
from tests.helpers.db import rows
from tests.helpers.system import hold_now, no_real_sleep

DOMAIN = "fenwrightroofing.test"
SITE = f"https://{DOMAIN}"
PAD = "<p>" + "We repair and replace roofs across Northvale. " * 20 + "</p>"
HOME = f"""<html><head><title>Fenwright Roofing | Northvale Roofers</title>
<meta property="og:site_name" content="Fenwright Roofing">
<script async src="https://www.googletagmanager.com/gtag/js?id=AW-000000"></script>
<script src="https://connect.facebook.net/en_US/fbevents.js"></script>
<link rel="stylesheet" href="/wp-content/themes/roof/style.css">
</head><body><h1>Roofing in Northvale</h1>{PAD}
<footer><p>&copy; 2026 Fenwright Roofing. Website by
<a href="https://brightgable.example">Brightgable Web Design</a></p></footer>
</body></html>"""
ROBOTS = "User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
SITEMAP = """<?xml version="1.0" encoding="UTF-8"?>
<urlset><url><loc>https://fenwrightroofing.test/</loc><lastmod>2025-06-01</lastmod></url>
<url><loc>https://fenwrightroofing.test/services</loc><lastmod>2026-01-10</lastmod></url>
<url><loc>https://fenwrightroofing.test/contact</loc></url></urlset>"""
CONTACT = f"""<html><body><h1>Contact</h1>{PAD}
<form action="/send" method="post"><input name="email"><button>Send</button></form>
</body></html>"""
TEAM = f"""<html><body><h1>Our team</h1>{PAD}
<h3>Odalys Fenwright</h3><p>Owner &amp; President</p>
<h3>Bram Okonjo</h3><p>Crew Lead</p></body></html>"""
CLOUDFLARE = "<html><head><title>Just a moment...</title></head><body>...</body></html>"

CODES = [
    "RUNNING_GOOGLE_ADS",
    "RUNNING_META_ADS",
    "TECH_STACK",
    "NO_SCHEMA_MARKUP",
    "NO_ONLINE_BOOKING",
    "INCUMBENT_AGENCY",
    "BLOCKS_AI_CRAWLERS",
    "SITE_PAGE_COUNT",
    "BLOG_STALE",
    "CONTACT_FORM_URL",
    "CONTACT_FOUND",
    "DECISION_MAKER_TITLE",
]


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    return no_real_sleep(monkeypatch)


@pytest.fixture
def web(monkeypatch):
    """The collector's real public_http client, answered by a fake internet."""
    return Web().wire(monkeypatch)


def install_site(web: Web) -> None:
    web.add(SITE, HOME)
    web.add(f"{SITE}/robots.txt", html(ROBOTS, headers={"content-type": "text/plain"}))
    web.add(f"{SITE}/sitemap.xml", html(SITEMAP, headers={"content-type": "application/xml"}))
    web.add(f"{SITE}/contact", CONTACT)
    web.add(f"{SITE}/team", TEAM)


async def company(state, domain=DOMAIN, name="Northvale, NC | Roofing Company") -> dict:
    cid = await state.add_company(Company(name=name, domain=domain))
    return {"id": cid, "name": name, "domain": domain}


def by_code(state) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in rows(state, "SELECT * FROM observations"):
        out.setdefault(r["signal_code"], []).append(r)
    return out


@pytest.mark.asyncio
async def test_profiling_a_site_stores_every_confirmed_signal_with_its_evidence(
    state, web, sleeps, monkeypatch
):
    now = hold_now(monkeypatch, P, datetime(2026, 12, 13, 15, 0, tzinfo=UTC))
    await confirm_signals(state, CODES)
    install_site(web)
    target = await company(state)

    n, run_id = await P.profile_companies(state, [target])

    found = by_code(state)
    assert n == sum(len(v) for v in found.values()) and run_id
    for r in (o for group in found.values() for o in group):
        assert (r["company_id"], r["collector"], r["run_id"]) == (target["id"], "profile", run_id)

    def one(code):
        (r,) = found[code]
        return r

    assert one("RUNNING_GOOGLE_ADS")["value_num"] == 1
    assert one("RUNNING_META_ADS")["value_num"] == 1
    assert "WordPress" in one("TECH_STACK")["value_text"]
    assert one("NO_SCHEMA_MARKUP")["value_num"] == 1
    assert one("NO_ONLINE_BOOKING")["value_num"] == 1
    assert one("NO_ONLINE_BOOKING")["evidence_url"] == SITE
    assert "Brightgable" in one("INCUMBENT_AGENCY")["value_text"]
    crawlers = one("BLOCKS_AI_CRAWLERS")
    assert (crawlers["value_num"], crawlers["evidence_url"]) == (1, f"{SITE}/robots.txt")
    pages = one("SITE_PAGE_COUNT")
    assert (pages["value_num"], pages["evidence_url"]) == (3, f"{SITE}/sitemap.xml")
    stale = one("BLOG_STALE")
    age = (now.date() - date(2026, 1, 10)).days
    assert (stale["value_num"], stale["value_text"]) == (age, "newest content 2026-01-10")
    form = one("CONTACT_FORM_URL")
    assert (form["value_text"], form["evidence_url"]) == (f"{SITE}/contact", f"{SITE}/contact")
    assert {r["value_text"] for r in found["CONTACT_FOUND"]} == {
        "Odalys Fenwright — Owner & President",
        "Bram Okonjo — Crew Lead",
    }
    owner = one("DECISION_MAKER_TITLE")
    assert (owner["value_text"], owner["evidence_url"]) == (
        "Odalys Fenwright — Owner & President",
        f"{SITE}/team",
    )

    (run,) = rows(state, "SELECT * FROM runs")
    assert (run["stage"], run["provider"], run["status"], run["records"]) == (
        "profile",
        "http",
        "completed",
        n,
    )
    (stored,) = rows(state, "SELECT name, profile_checked_at FROM companies")
    assert stored["name"] == "Fenwright Roofing", "renamed to what the site calls itself"
    assert stored["profile_checked_at"] is not None
    assert len(sleeps) == 1 and 0.4 <= sleeps[0] <= 1.2, "a polite pause per company"


@pytest.mark.asyncio
async def test_unconfirmed_signals_are_not_collected(state, web):
    await confirm_signals(state, ["RUNNING_GOOGLE_ADS"])
    install_site(web)
    await P.profile_companies(state, [await company(state)])
    assert set(by_code(state)) == {"RUNNING_GOOGLE_ADS"}
    assert f"{SITE}/robots.txt" not in web.urls(), "no fetch for a signal nobody asked for"


@pytest.mark.asyncio
async def test_a_challenged_site_is_checked_but_not_retried_on_every_variant(state, web):
    await confirm_signals(state, CODES)
    web.add(SITE, html(CLOUDFLARE, 403))
    target = await company(state)
    n, _ = await P.profile_companies(state, [target])
    assert n == 0 and rows(state, "SELECT * FROM observations") == []
    assert web.urls() == [SITE], "every variant lands on the same challenge"
    assert rows(state, "SELECT profile_checked_at FROM companies")[0]["profile_checked_at"]


@pytest.mark.asyncio
async def test_an_unreachable_site_is_checked_after_trying_each_variant(state, web):
    await confirm_signals(state, CODES)
    target = await company(state)
    n, _ = await P.profile_companies(state, [target])
    assert n == 0
    assert web.urls() == [SITE, f"https://www.{DOMAIN}", f"http://{DOMAIN}", f"http://www.{DOMAIN}"]
    assert rows(state, "SELECT profile_checked_at FROM companies")[0]["profile_checked_at"]
    (run,) = rows(state, "SELECT status, records FROM runs")
    assert run == {"status": "completed", "records": 0}


@pytest.mark.asyncio
async def test_ycombinator_is_never_read_even_when_it_is_on_file(state, web):
    await confirm_signals(state, CODES)
    targets = [
        await company(state, "ycombinator.com", "Y Combinator"),
        await company(state, "news.ycombinator.com", "Hacker News"),
        await company(state, "workatastartup.com", "Work at a Startup"),
    ]
    await P.profile_companies(state, targets)
    assert web.requests == []


@pytest.mark.asyncio
async def test_nothing_runs_until_a_signal_is_confirmed(state, web):
    assert await P.profile_companies(state, [await company(state)]) == (0, "")
    assert web.requests == [] and rows(state, "SELECT * FROM runs") == []


@pytest.mark.asyncio
async def test_a_run_that_dies_is_recorded_as_failed(state, web, monkeypatch):
    await confirm_signals(state, CODES)
    install_site(web)

    async def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(state, "add_observations", broken)
    with pytest.raises(RuntimeError, match="database is locked"):
        await P.profile_companies(state, [await company(state)])
    (run,) = rows(state, "SELECT status, error, ended_at FROM runs")
    assert run["status"] == "failed" and run["error"] == "database is locked" and run["ended_at"]


@pytest.mark.asyncio
async def test_the_client_only_exists_inside_async_with():
    collector = P.ProfileCollector(None, set())
    with pytest.raises(RuntimeError, match="outside 'async with'"):
        _ = collector.client


@pytest.mark.parametrize(
    "answer",
    [
        html("<p>gone</p>", 410),
        httpx.Response(200, headers={"content-type": "image/png"}, content=b"\x89PNG"),
        httpx.ConnectError("refused"),
    ],
    ids=["not-200", "not-a-page", "network-error"],
)
@pytest.mark.asyncio
async def test_a_page_that_cannot_be_read_is_empty_not_an_error(web, answer):
    web.add(SITE, answer)
    async with P.ProfileCollector(None, set()) as collector:
        assert await collector._get(SITE) == ""
        assert collector.challenged == set()


# ── Tech detection: distinctive hosts, not words ──


def test_tech_detection_finds_script_hosts_and_generator_tags():
    page = (
        '<script src="https://js.hs-scripts.com/1.js"></script>'
        '<link href="/wp-content/x.css">'
        '<script src="https://js.stripe.com/v3"></script>'
    )
    assert detect_tech(page) == ["HubSpot", "Stripe", "WordPress"]
    assert detect_tech("") == []


def test_tech_detection_only_reads_the_first_max_bytes():
    page = "<p>" + "x" * 1000 + '</p><script src="https://js.stripe.com/v3"></script>'
    assert detect_tech(page, max_bytes=500) == []
    assert detect_tech(page) == ["Stripe"]


@pytest.mark.parametrize(
    "page, tool",
    [
        ("<p>We moved our parts shop from WooCommerce last spring.</p>", "WooCommerce"),
        (
            '<a href="https://jobs.northvaleworkforce.community.example/">Workforce board</a>',
            "Salesforce",
        ),
    ],
    ids=["woocommerce-in-prose", "force-dot-com-inside-another-host"],
)
def test_tech_detection_ignores_words_that_only_look_like_a_tool(page, tool):
    """tech_detect: "match distinctive script hosts, cookie names, or
    generator tags — not generic words — so false positives stay rare"."""
    assert tool not in detect_tech(page)


@pytest.mark.parametrize(
    "page",
    [
        '<form action="https://webto.salesforce.com/servlet/servlet.WebToLead?encoding=UTF-8">',
        '<script src="https://example-org.my.salesforce.com/embeddedservice/5.0/esw.min.js">',
        '<iframe src="https://example-org.force.com/support"></iframe>',
    ],
    ids=["web-to-lead-form", "my-salesforce-org", "force-dot-com-site"],
)
def test_tech_detection_finds_salesforce_by_its_own_hosts(page):
    assert detect_tech(page) == ["Salesforce"]


# ── ATS feeds: anything unexpected is skipped, never raised ──


def test_epoch_milliseconds_out_of_range_give_no_date():
    assert ats._day(1_700_000_000_000) == "2023-11-14"
    assert ats._day(10**20) == ""
    assert ats._day(True) == ""


def test_greenhouse_skips_malformed_departments_and_repeated_jobs():
    feed = {
        "departments": [
            "not a department",
            {"name": "Ops", "jobs": "not a list"},
            {
                "name": "Operations",
                "jobs": [
                    {"id": 1, "title": "Office Manager", "location": {"name": "Northvale"}},
                    {"id": 1, "title": "Office Manager"},
                ],
            },
        ]
    }
    (job,) = ats.parse_feed("greenhouse", feed)
    assert (job.title, job.department, job.location) == (
        "Office Manager",
        "Operations",
        "Northvale",
    )


def test_lever_and_workable_skip_untitled_roles():
    (lever,) = ats.parse_feed("lever", [{"categories": {}}, {"text": "Estimator", "categories": 3}])
    assert (lever.title, lever.department) == ("Estimator", "")
    workable = ats.parse_feed(
        "workable", {"jobs": [{"city": "Northvale"}, {"title": "Roofer", "telecommuting": True}]}
    )
    assert [(j.title, j.location) for j in workable] == [("Roofer", "Remote")]


@pytest.mark.asyncio
async def test_an_oversized_feed_without_a_length_is_cut_off_while_streaming(monkeypatch):
    monkeypatch.setattr(ats, "MAX_FEED_BYTES", 64)

    async def chunks():
        for _ in range(10):
            yield b'{"jobs": [' + b" " * 20

    def answer(request):
        resp = httpx.Response(200, headers={"content-type": "application/json"}, content=chunks())
        assert "content-length" not in resp.headers, "a streamed body states no length"
        return resp

    web = Web().wire(monkeypatch).add("https://boards-api.greenhouse.io/*", answer)
    async with web.public_client() as client:  # the collector's own kind
        assert await ats.read_board(client, ats.Board("greenhouse", "fenwright")) is None
    assert len(web.requests) == 1


@pytest.mark.asyncio
async def test_a_board_feed_is_read_in_one_request(monkeypatch):
    feed = {"departments": [{"name": "Ops", "jobs": [{"id": 7, "title": "COO"}]}]}
    web = Web().wire(monkeypatch).add(ats.feed_url(ats.Board("greenhouse", "fenwright")), js(feed))
    async with web.public_client() as client:
        (job,) = await ats.read_board(client, ats.Board("greenhouse", "fenwright")) or []
    assert job.title == "COO"
    (req,) = web.requests
    assert req.headers["Accept"] == "application/json"


# ── The people finder's edges ──


def test_structured_data_skips_broken_blocks_and_organisations_named_as_founders():
    page = """
    <script type="application/ld+json">{ not json </script>
    <script type="application/ld+json">{"@type": "RoofingContractor",
      "founder": [{"@type": "Organization", "name": "Fenwright Holdings"},
                  {"@id": "#odalys"}],
      "@graph": [{"@id": "#odalys", "@type": "Person", "name": "Odalys Fenwright",
                  "jobTitle": "Owner"}]}</script>"""
    (person,) = people_mod.people_from_schema(page, f"{SITE}/about")
    assert (person["first_name"], person["last_name"], person["title"]) == (
        "Odalys",
        "Fenwright",
        "Owner",
    )
    assert person["owner"] is True


def test_owner_rank_orders_owners_then_partners():
    assert people_mod.owner_rank("Owner") == 100
    assert people_mod.owner_rank("Crew Lead", owner=True) == 90
    assert people_mod.owner_rank("Partner") > people_mod.owner_rank("General Manager")


def test_published_addresses_ignore_junk_and_decode_cloudflare():
    key = 0x2A
    encoded = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in "office@fenwrightroofing.test")
    page = (
        f'<a href="/cdn-cgi/l/email-protection#{encoded}">[email protected]</a>'
        '<a href="mailto:not-an-address">x</a>'
        '<img src="logo@2x.png">'
    )
    assert people_mod.emails_on_page(page) == ["office@fenwrightroofing.test"]


def test_schema_email_in_json_ld_is_found():
    page = (
        '<script type="application/ld+json">{"email": "mailto:info@fenwrightroofing.test"}</script>'
    )
    assert people_mod.emails_on_page(page) == ["info@fenwrightroofing.test"]
