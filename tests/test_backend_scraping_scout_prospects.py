"""Scout's prospecting strategies end to end, against a fake internet and a
real (temporary) database. Every test reads the rows back from the SQLite
file: the point is what Scout stored, not what a call returned.
"""

import json
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import quote_plus

import pytest

import sellbird.agents.scout as scout_mod
import sellbird.integrations.email_finder as ef
from sellbird.config import EnvConfig
from sellbird.integrations.email_finder import EmailResult
from sellbird.models.company import Company
from tests.helpers.backend_scraping import (
    FakeBrain,
    Web,
    confirm_signals,
    js,
    make_scout,
    scout_config,
)
from tests.helpers.db import rows
from tests.helpers.system import hold_now, no_real_sleep

DOMAIN = "fenwrightroofing.test"
HOME_URL = f"https://{DOMAIN}"
ABOUT_URL = f"{HOME_URL}/about-us"
LI_URL = "https://www.linkedin.com/in/example-person-0001"
SEARCH_1 = '"roofing contractor" "Northvale, NC" company'
SEARCH_2 = 'top "roofing contractor" companies Northvale, NC'
DIRECTORY_1 = 'site:g2.com/categories "roofing contractor"'
NOW = datetime(2026, 12, 13, 15, 0, tzinfo=UTC)  # the clock the Scout and Hunter count by
TODAY = NOW.date().isoformat()
MONTH = NOW.strftime("%Y-%m")

HOME = """<html><head>
<title>Fenwright Roofing | Northvale Roofers</title>
<meta name="description" content="Family-owned roofing contractor in Northvale.">
<meta property="og:site_name" content="Fenwright Roofing">
<script src="https://js.hs-scripts.com/0000000.js"></script>
<link rel="stylesheet" href="/wp-content/themes/roofer/style.css">
</head><body>
<nav><a href="/">Home</a> <a href="/about-us">About Us</a> <a href="/contact">Contact</a></nav>
<h1>Roof repair and replacement in Northvale</h1>
<p>Call us for a free estimate.</p>
</body></html>"""
ABOUT = """<html><head><title>About Us | Fenwright Roofing</title></head><body>
<nav><a href="/">Home</a> <a href="/about-us">About Us</a> <a href="/contact">Contact</a></nav>
<h1>About Fenwright Roofing</h1>
<div class="team"><h3>Odalys Fenwright</h3><p>Owner &amp; President</p>
<h3>Bram Okonjo</h3><p>Crew Lead</p></div>
<p>Odalys started Fenwright Roofing after twenty years on Northvale roofs.</p>
</body></html>"""
CONTACT = """<html><head><title>Contact | Fenwright Roofing</title></head><body>
<p>Email <a href="mailto:office@fenwrightroofing.test">office@fenwrightroofing.test</a></p>
</body></html>"""
CAREERS = """<html><body><h1>Careers</h1>
<ul><li>Office Manager</li><li>Roofing Laborer</li></ul></body></html>"""
NAMELESS_HOME = """<html><head><title>Harlow Gutters</title></head><body>
<nav><a href="/">Home</a> <a href="/services">Services</a> <a href="/contact">Contact</a></nav>
<p>Gutters cleaned and repaired.</p></body></html>"""
NAMELESS_CONTACT = """<html><body><p>Write to
<a href="mailto:info@harlowgutters.example">info@harlowgutters.example</a></p></body></html>"""


def ddg(query: str) -> str:
    return f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"


def ddg_page(*links: str) -> str:
    return "".join(
        f'<div class="result"><a class="result__a" href="{u}">x</a>'
        f'<a class="result__snippet">A result.</a></div>'
        for u in links
    )


def install_site(web: Web, domain: str = DOMAIN, home: str = HOME, **pages: str) -> None:
    web.add(f"https://{domain}", home)
    for path, body in pages.items():
        web.add(f"https://{domain}/{path.replace('_', '-')}", body)


@pytest.fixture
def web(monkeypatch):
    """The Scout's real public_http client, answered by a fake internet."""
    return Web().wire(monkeypatch)


@pytest.fixture
def emails(monkeypatch):
    """find_email and the inbox check, without DNS or a verifier."""
    asked: list[tuple[str, str, str]] = []

    async def find_email(first, last, domain, **kwargs):
        asked.append((first, last, domain))
        return EmailResult(f"{first}.{last}@{domain}".lower(), "verified")

    async def verify_published_address(email, env=None):
        return "risky"

    monkeypatch.setattr(scout_mod, "find_email", find_email)
    monkeypatch.setattr(scout_mod, "verify_published_address", verify_published_address)
    return asked


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    return no_real_sleep(monkeypatch)


@pytest.fixture(autouse=True)
def _held_clock(monkeypatch):
    """A signal's day and Hunter's monthly count read NOW, never the real
    clock, so neither can turn over between the code's read and the test's."""
    hold_now(monkeypatch, scout_mod, NOW)
    hold_now(monkeypatch, ef, NOW)


async def add_company(state, domain=DOMAIN, name="Fenwright Roofing", **kw) -> str:
    return await state.add_company(
        Company(name=name, domain=domain, industry="roofing contractor", **kw)
    )


def company_rows(state):
    return rows(state, "SELECT * FROM companies ORDER BY created_at")


def prospect_rows(state, where: str = "1=1", params: tuple = ()):
    return rows(state, f"SELECT * FROM prospects WHERE {where} ORDER BY first_name", params)


# ── Company discovery: search → site → company, signals, owner ──


def discovery_web(web: Web) -> None:
    web.add(
        ddg(SEARCH_1),
        ddg_page(
            "https://www.linkedin.com/company/example-company-0001",
            "https://www.crunchbase.com/organization/example-company-0001",
            f"{HOME_URL}/",
        ),
    )
    install_site(web, about_us=ABOUT, contact=CONTACT, careers=CAREERS)


def discovery_scout(state, brain=None):
    return make_scout(
        state,
        config=scout_config(hiring_signals=["office manager"]),
        brain=brain or FakeBrain(reply=[{"index": 1, "score": 88, "personalization": "Storms."}]),
    )


@pytest.mark.asyncio
async def test_company_discovery_stores_the_company_its_signals_and_its_owner(state, web, emails):
    await confirm_signals(state, ["LIKELY_OWNER"])
    discovery_web(web)
    brain = FakeBrain(reply=[{"index": 1, "score": 88, "personalization": "Storms."}])
    s = discovery_scout(state, brain)

    assert await s._prospect_via_company_discovery() == 1

    (company,) = company_rows(state)
    assert company["domain"] == DOMAIN
    assert company["name"] == "Fenwright Roofing"
    assert company["website"] == HOME_URL
    assert company["description"] == "Family-owned roofing contractor in Northvale."
    assert company["industry"] == "roofing contractor"
    assert company["source"] == "web_search"
    assert company["source_url"] == f"{HOME_URL}/", "provenance: the search result it came from"
    assert json.loads(company["tech_stack_json"]) == ["HubSpot", "WordPress"]
    assert json.loads(company["signals_json"]) == [
        {"type": "hiring", "detail": "Office Manager", "found_at": TODAY}
    ]

    (owner,) = prospect_rows(state)
    assert (owner["first_name"], owner["last_name"]) == ("Odalys", "Fenwright")
    assert owner["title"] == "Owner & President"
    assert owner["seniority"] == "c_suite"
    assert owner["email"] == "odalys.fenwright@fenwrightroofing.test"
    assert owner["email_status"] == "verified" and owner["email_verified"] == 1
    assert owner["company_id"] == company["id"]
    assert owner["company"] == "Fenwright Roofing"
    assert owner["source"] == "company_website"
    assert owner["source_url"] == ABOUT_URL, "provenance: the page that named her"
    assert owner["score"] == 88
    assert emails == [("Odalys", "Fenwright", DOMAIN)], "the crew lead is not an ICP title"

    (obs,) = rows(state, "SELECT * FROM observations")
    assert obs["signal_code"] == "LIKELY_OWNER"
    assert obs["company_id"] == company["id"]
    assert obs["collector"] == "people"
    assert obs["value_num"] == 1
    assert obs["confidence"] == 0.9, "an explicit owner title"
    assert obs["evidence_url"] == ABOUT_URL
    assert "Odalys Fenwright" in obs["value_text"]

    (_, call) = brain.calls[0]
    assert call == {
        "session_id": "sellbird-scout-score",
        "agent": "scout",
        "task": "score_contacts",
    }


@pytest.mark.asyncio
async def test_noise_sites_in_search_results_are_never_read_or_stored(state, web, emails):
    discovery_web(web)
    await discovery_scout(state)._prospect_via_company_discovery()
    assert "www.linkedin.com" not in web.hosts()
    assert "www.crunchbase.com" not in web.hosts()
    assert [c["domain"] for c in company_rows(state)] == [DOMAIN]


VET_HOME = """<html><head><title>Northvale Animal Hospital</title>
<meta name="description" content="Vets for Northvale's cats and dogs."></head>
<body><p>Book a visit.</p></body></html>"""


@pytest.mark.parametrize(
    "domain", ["northvaleanimalhospital.example", "northsidemedicalcenter.example"]
)
@pytest.mark.asyncio
async def test_an_animal_hospital_found_in_search_is_kept(state, web, emails, domain):
    """Discovery's own filters (hospitals, medical centers) are not Scout's
    noise: a vet clinic or a clinic group is a typical prospect."""
    web.add(ddg(SEARCH_1), ddg_page(f"https://{domain}/"))
    install_site(web, domain, VET_HOME)
    await discovery_scout(state)._prospect_via_company_discovery()
    assert web.requested(f"https://{domain}") >= 1, "the site was never read"
    assert [c["domain"] for c in company_rows(state)] == [domain]


@pytest.mark.asyncio
async def test_claude_scoring_keeps_the_factual_signal_note(state, web, emails):
    """_enrich_company_signals: the note "seeds prospects' personalization_notes
    so the Writer references something true and current"."""
    discovery_web(web)
    await discovery_scout(state)._prospect_via_company_discovery()
    (owner,) = prospect_rows(state)
    assert "Signal: hiring Office Manager" in owner["personalization_notes"]


@pytest.mark.asyncio
async def test_scoring_falls_back_to_the_heuristic_when_claude_fails(state, web, emails):
    discovery_web(web)
    s = discovery_scout(state, FakeBrain(error=RuntimeError("quota")))
    assert await s._prospect_via_company_discovery() == 1
    (owner,) = prospect_rows(state)
    assert owner["score"] == 100, "owner title, c-suite, industry, verified, hiring"
    assert owner["personalization_notes"].startswith("Signal: hiring Office Manager")
    assert "Tech on site: HubSpot, WordPress" in owner["personalization_notes"]


@pytest.mark.parametrize("claude_score, stored", [(250, 100), ("high", 100), (12, None)])
@pytest.mark.asyncio
async def test_claude_scores_are_clamped_and_poor_fits_are_dropped(
    state, web, emails, claude_score, stored
):
    discovery_web(web)
    brain = FakeBrain(reply=[{"index": 1, "score": claude_score}, {"index": 9, "score": 5}, "x"])
    await discovery_scout(state, brain)._prospect_via_company_discovery()
    got = [r["score"] for r in prospect_rows(state)]
    assert got == ([] if stored is None else [stored])


@pytest.mark.asyncio
async def test_a_known_company_is_not_discovered_again(state, web, emails):
    discovery_web(web)
    await add_company(state)
    assert await discovery_scout(state)._prospect_via_company_discovery() == 0
    assert len(company_rows(state)) == 1
    assert not any(u.startswith(HOME_URL) for u in web.urls())


@pytest.mark.asyncio
async def test_search_never_reads_ycombinator_pitchbook_or_workatastartup(state, web, emails):
    """CLAUDE.md: Sellbird never reads ycombinator.com, the accelerators'
    directories, Crunchbase, PitchBook or LinkedIn."""
    web.add(
        ddg(SEARCH_1),
        ddg_page(
            "https://www.ycombinator.com/companies/example-company-0001",
            "https://pitchbook.com/profiles/company/000000-00",
            "https://www.workatastartup.com/companies/example-company-0001",
        ),
    )
    await discovery_scout(state)._prospect_via_company_discovery()
    read = web.hosts()
    for host in ("ycombinator.com", "pitchbook.com", "workatastartup.com"):
        assert not any(h == host or h.endswith(f".{host}") for h in read), host
    assert company_rows(state) == []


@pytest.mark.asyncio
async def test_directory_search_never_reads_linkedin_or_crunchbase_pages(state, web, emails):
    web.add(
        ddg(DIRECTORY_1),
        ddg_page(
            "https://www.linkedin.com/company/example-company-0002",
            "https://www.crunchbase.com/hub/example-hub-0001",
        ),
    )
    await discovery_scout(state)._find_companies_via_directories()
    assert web.hosts() & {"www.linkedin.com", "www.crunchbase.com"} == set()


# ── Hunter: named people from the paid lookup ──


def hunter_person(first, last, position, status, **kw):
    return {
        "first_name": first,
        "last_name": last,
        "position": position,
        "value": f"{first}@{DOMAIN}".lower(),
        "verification": {"status": status},
        **kw,
    }


@pytest.fixture
def hunter(monkeypatch):
    calls: list[tuple[str, str]] = []
    answer: dict = {"people": []}

    async def domain_people(domain, api_key, limit=10):
        calls.append((domain, api_key))
        return answer["people"]

    monkeypatch.setattr(ef, "hunter_domain_people", domain_people)
    monkeypatch.delenv("HUNTER_MONTHLY_SEARCHES", raising=False)
    return SimpleNamespace(calls=calls, answer=answer)


def hunter_scout(state):
    return make_scout(state, env=EnvConfig(hunter_api_key="test-hunter-key"))


@pytest.mark.asyncio
async def test_hunter_people_are_stored_with_their_verification(state, hunter):
    company_id = await add_company(state)
    hunter.answer["people"] = [
        hunter_person("Odalys", "Fenwright", "Owner", "valid", linkedin=LI_URL),
        hunter_person("Ines", "Varga", "Owner", "accept_all"),
        hunter_person("Bram", "Okonjo", "Crew Lead", "valid"),
        "not a person",
    ]
    assert await hunter_scout(state)._prospect_via_hunter() == 2

    assert hunter.calls == [(DOMAIN, "test-hunter-key")]
    ines, odalys = prospect_rows(state)
    assert odalys["email"] == "odalys@fenwrightroofing.test"
    assert odalys["email_status"] == "verified" and odalys["email_verified"] == 1
    assert odalys["linkedin_url"] == LI_URL
    assert ines["email_status"] == "risky" and ines["email_verified"] == 0
    for p in (odalys, ines):
        assert p["company_id"] == company_id
        assert p["company"] == "Fenwright Roofing"
        assert p["source"] == "hunter_domain_search"
        assert p["source_url"] == HOME_URL

    (used,) = rows(
        state, "SELECT value FROM settings WHERE key = ?", (f"hunter_domain_search_count:{MONTH}",)
    )
    assert used["value"] == "1", "the search is counted against the monthly budget"
    (company,) = company_rows(state)
    assert company["prospects_checked_at"] is not None


@pytest.mark.parametrize(
    "hunter_status, stored",
    [
        ("valid", "verified"),
        ("accept_all", "risky"),
        ("invalid", "invalid"),
        ("disposable", "invalid"),
        ("webmail", "guess"),
        ("", "guess"),
    ],
)
@pytest.mark.asyncio
async def test_hunter_verdicts_map_onto_sellbirds_email_status(
    state, hunter, hunter_status, stored
):
    await add_company(state)
    hunter.answer["people"] = [hunter_person("Odalys", "Fenwright", "Owner", hunter_status)]
    await hunter_scout(state)._prospect_via_hunter()
    (p,) = prospect_rows(state)
    assert p["email_status"] == stored
    assert p["email_verified"] == (1 if stored == "verified" else 0)


@pytest.mark.asyncio
async def test_hunter_spends_nothing_once_the_month_is_used_up(state, hunter, monkeypatch):
    monkeypatch.setenv("HUNTER_MONTHLY_SEARCHES", "0")
    await add_company(state)
    assert await hunter_scout(state)._prospect_via_hunter() == 0
    assert hunter.calls == []
    assert rows(state, "SELECT * FROM settings WHERE key LIKE 'hunter_domain_search_count:%'") == []
    assert company_rows(state)[0]["prospects_checked_at"] is None


@pytest.mark.asyncio
async def test_a_hunter_miss_still_leaves_the_company_to_the_free_site_read(
    state, hunter, web, emails
):
    """run(): the backfill covers "companies already on file ... with zero
    prospects". A Hunter lookup that found nobody must not hide the company
    from that free site read for two weeks."""
    install_site(web, about_us=ABOUT)
    await add_company(state)
    s = hunter_scout(state)
    assert await s._prospect_via_hunter() == 0
    await s._prospect_via_known_companies()
    assert web.requested(HOME_URL) >= 1, "the company's own site was never read"
    assert [p["first_name"] for p in prospect_rows(state)] == ["Odalys"]


@pytest.mark.asyncio
async def test_hunter_asks_about_a_domain_once_even_if_the_site_read_never_marks_it(state, hunter):
    """A miss leaves the company to the free site read. When that read never
    marks it checked (it failed, or wasn't reached), the next cycle must not
    spend another of the month's searches on the same domain."""
    await add_company(state)
    assert await hunter_scout(state)._prospect_via_hunter() == 0
    assert await hunter_scout(state)._prospect_via_hunter() == 0  # the next cycle

    assert hunter.calls == [(DOMAIN, "test-hunter-key")]
    (used,) = rows(
        state, "SELECT value FROM settings WHERE key = ?", (f"hunter_domain_search_count:{MONTH}",)
    )
    assert used["value"] == "1"
    assert company_rows(state)[0]["prospects_checked_at"] is None, "still the site read's turn"


# ── Backfill: companies already on file with nobody to email ──


@pytest.mark.asyncio
async def test_backfill_reads_known_companies_and_stores_who_they_name(state, web, emails):
    fenwright = await add_company(state, source="discover:osm")
    harlow = await add_company(state, domain="harlowgutters.example", name="Harlow Gutters")
    install_site(web, about_us=ABOUT, contact=CONTACT)
    install_site(web, "harlowgutters.example", NAMELESS_HOME, contact=NAMELESS_CONTACT)

    assert await make_scout(state)._prospect_via_known_companies() == 2

    named = prospect_rows(state, "company_id = ?", (fenwright,))
    assert [(p["first_name"], p["source"]) for p in named] == [("Odalys", "known_company_backfill")]
    (inbox,) = prospect_rows(state, "company_id = ?", (harlow,))
    assert inbox["email"] == "info@harlowgutters.example"
    assert inbox["source"] == "company_inbox"
    assert inbox["email_status"] == "risky"
    assert inbox["title"] == "General inbox"
    assert all(c["prospects_checked_at"] for c in company_rows(state))


@pytest.mark.asyncio
async def test_backfill_rotates_past_a_site_that_cannot_be_read(state, web, emails):
    await add_company(state)
    s = make_scout(state)
    assert await s._prospect_via_known_companies() == 0
    assert company_rows(state)[0]["prospects_checked_at"] is not None
    first_pass = len(web.requests)
    assert first_pass > 0
    assert await make_scout(state)._prospect_via_known_companies() == 0
    assert len(web.requests) == first_pass, "checked within 14 days: not read again"


@pytest.mark.asyncio
async def test_no_owner_observation_unless_the_signal_is_confirmed(state, web, emails):
    await confirm_signals(state, [])
    await add_company(state)
    install_site(web, about_us=ABOUT)
    assert await make_scout(state)._prospect_via_known_companies() == 1
    assert rows(state, "SELECT * FROM observations") == []


# ── LinkedIn (the opt-in browser channel), faked ──


class FakeLinkedIn:
    instances: list["FakeLinkedIn"] = []

    def __init__(self, email, password, *, logged_in=True, profiles=()):
        self.credentials = (email, password)
        self.logged_in = logged_in
        self.profiles = list(profiles)
        self.searches: list[dict] = []
        self.stopped = False
        FakeLinkedIn.instances.append(self)

    async def start(self):
        return None

    async def login(self):
        return self.logged_in

    async def search_people(self, **kwargs):
        self.searches.append(kwargs)
        return self.profiles

    async def stop(self):
        self.stopped = True


def linkedin_scout(state, monkeypatch, *, logged_in=True, profiles=()):
    FakeLinkedIn.instances = []
    monkeypatch.setattr(
        scout_mod,
        "LinkedInAutomation",
        lambda e, p: FakeLinkedIn(e, p, logged_in=logged_in, profiles=profiles),
    )
    return make_scout(
        state,
        config=scout_config(linkedin=True),
        env=EnvConfig(linkedin_email="seller@example.com", linkedin_password="test-password"),
    )


@pytest.mark.asyncio
async def test_linkedin_profiles_become_a_company_and_a_prospect(state, web, emails, monkeypatch):
    web.add("https://example.com", "<html><body>Example</body></html>")
    profile = {
        "first_name": "Odalys",
        "last_name": "Fenwright",
        "title": "Owner",
        "company": "Example LLC",
        "linkedin_url": LI_URL,
    }
    s = linkedin_scout(state, monkeypatch, profiles=[profile, {"first_name": "", "title": "x"}])
    assert await s._prospect_via_linkedin() == 1

    (li,) = FakeLinkedIn.instances
    assert li.credentials == ("seller@example.com", "test-password")
    assert li.searches == [{"keywords": "Owner roofing contractor", "max_results": 10}]
    assert li.stopped
    assert [r.method for r in web.requests] == ["HEAD"], "domain guessed with one HEAD"

    (company,) = company_rows(state)
    assert (company["domain"], company["name"]) == ("example.com", "Example LLC")
    assert company["source"] == "linkedin_search"
    (p,) = prospect_rows(state)
    assert p["linkedin_url"] == LI_URL and p["source_url"] == LI_URL
    assert p["source"] == "linkedin_search"
    assert p["email"] == "odalys.fenwright@example.com" and p["email_status"] == "verified"
    assert p["company_id"] == company["id"]


@pytest.mark.asyncio
async def test_a_failed_linkedin_login_stores_nothing_and_closes_the_browser(
    state, web, emails, monkeypatch
):
    s = linkedin_scout(state, monkeypatch, logged_in=False)
    assert await s._prospect_via_linkedin() == 0
    (li,) = FakeLinkedIn.instances
    assert li.stopped and li.searches == []
    assert prospect_rows(state) == [] and company_rows(state) == []


@pytest.mark.asyncio
async def test_guessing_a_domain_tries_com_io_co_with_head_requests(state, web):
    s = make_scout(state)
    assert await s._guess_domain("Example LLC") == ""
    assert [r.method for r in web.requests] == ["HEAD", "HEAD", "HEAD"]
    assert [r.url.host.rsplit(".", 1)[1] for r in web.requests] == ["com", "io", "co"]
    assert await s._guess_domain("  , Inc") == ""


# ── Profile search: LinkedIn profiles found through a search engine ──


SERPER = "https://google.serper.dev/search"


def profile_scout(state):
    return make_scout(
        state,
        config=scout_config(linkedin=True),
        env=EnvConfig(serper_api_key="test-serper-key"),
    )


@pytest.mark.asyncio
async def test_profile_search_stores_named_profiles_without_visiting_linkedin(state, web):
    web.add(
        SERPER,
        js(
            {
                "organic": [
                    {"link": LI_URL, "snippet": "Odalys Fenwright - Owner - Fenwright Roofing"},
                    {
                        "link": "https://www.linkedin.com/company/example-company-0001",
                        "snippet": "x",
                    },
                ]
            }
        ),
    )
    assert await profile_scout(state)._prospect_via_profile_search() == 1
    (req,) = web.requests
    assert json.loads(req.content)["q"] == (
        'site:linkedin.com/in "Owner" "roofing contractor" "Northvale, NC"'
    )
    (p,) = prospect_rows(state)
    assert (p["first_name"], p["last_name"], p["title"]) == ("Odalys", "Fenwright", "Owner")
    assert p["linkedin_url"] == LI_URL and p["source"] == "web_search"
    assert web.hosts() == {"google.serper.dev"}


@pytest.mark.asyncio
async def test_profile_search_takes_the_name_from_the_profile_not_the_headline(state, web):
    """LinkedIn's own boilerplate snippet starts with two capitalised words
    that are not a name; the profile's URL has the real one (here the made-up
    /in/example-person-0001, so "Example Person")."""
    web.add(
        SERPER,
        js(
            {
                "organic": [
                    {
                        "link": LI_URL,
                        "snippet": "Experienced Owner with a demonstrated history of working "
                        "in the construction industry.",
                    }
                ]
            }
        ),
    )
    await profile_scout(state)._prospect_via_profile_search()
    (p,) = prospect_rows(state)
    assert (p["first_name"], p["last_name"]) == ("Example", "Person")


# ── Job boards (python-jobspy is optional: faked here) ──


class FakeFrame:
    def __init__(self, records):
        self.records = records
        self.empty = not records

    def to_dict(self, orient):
        assert orient == "records"
        return self.records


def install_jobspy(monkeypatch, records):
    calls: list[dict] = []

    def scrape_jobs(**kwargs):
        calls.append(kwargs)
        return FakeFrame(records)

    monkeypatch.setitem(sys.modules, "jobspy", SimpleNamespace(scrape_jobs=scrape_jobs))
    return calls


@pytest.mark.asyncio
async def test_a_job_posting_becomes_a_company_with_a_hiring_signal(
    state, web, emails, monkeypatch
):
    calls = install_jobspy(
        monkeypatch,
        [
            {
                "company": "Example LLC",
                "title": "Office Manager",
                "job_url": "https://jobs.example/1",
            },
            {"company": "example llc", "title": "Office Manager (duplicate)"},
            {"company": "", "title": "No company"},
        ],
    )
    install_site(web, "example.com", HOME, about_us=ABOUT)
    s = make_scout(
        state, config=scout_config(hiring_signals=["office manager"]), brain=FakeBrain([])
    )
    assert await s._prospect_via_hiring_boards() == 1

    (call,) = calls
    assert call["search_term"] == "office manager"
    assert call["location"] == "Northvale, NC"
    assert call["site_name"] == ["indeed"]
    assert call["hours_old"] == 24 * 14

    (company,) = company_rows(state)
    assert company["domain"] == "example.com"
    assert company["source"] == "job_board"
    assert company["source_url"] == "https://jobs.example/1"
    assert json.loads(company["signals_json"]) == [
        {"type": "hiring", "detail": "Office Manager", "found_at": TODAY}
    ]
    assert json.loads(company["tech_stack_json"]) == ["HubSpot", "WordPress"]
    (p,) = prospect_rows(state)
    assert p["source"] == "job_board" and p["company_id"] == company["id"]
    assert p["personalization_notes"] == (
        "Signal: hiring Office Manager (posted on job board). Tech on site: HubSpot, WordPress"
    )


@pytest.mark.asyncio
async def test_job_boards_are_skipped_when_jobspy_is_not_installed(state, web, monkeypatch):
    monkeypatch.setitem(sys.modules, "jobspy", None)
    assert await make_scout(state)._prospect_via_hiring_boards() == 0
    assert web.requests == [] and company_rows(state) == []


# ── Buying signals from the company's own site ──


@pytest.mark.asyncio
async def test_signals_are_stored_once_however_often_the_site_is_scanned(state, web):
    company_id = await add_company(state)
    web.add(HOME_URL, HOME)
    web.add(f"{HOME_URL}/jobs", CAREERS)  # /careers is missing: the next path answers
    s = make_scout(state, config=scout_config(hiring_signals=["office manager"]))
    note = await s._enrich_company_signals(company_id, DOMAIN)
    assert note == "Signal: hiring Office Manager. Tech on site: HubSpot, WordPress"
    await s._enrich_company_signals(company_id, DOMAIN)
    (company,) = company_rows(state)
    assert json.loads(company["tech_stack_json"]) == ["HubSpot", "WordPress"]
    assert [s["detail"] for s in json.loads(company["signals_json"])] == ["Office Manager"]


@pytest.mark.asyncio
async def test_hiring_signals_match_whole_words_not_fragments(state, web):
    """ats.matching_roles: "cto" doesn't match "Director". Scout's careers
    scan must not record a Homeowner Consultant as an Owner opening, or a
    Line Cook as a COO one."""
    company_id = await add_company(state)
    web.add(
        f"{HOME_URL}/careers",
        "<ul><li>Homeowner Consultant</li><li>Office Coordinator</li><li>Line Cook</li>"
        "<li>Director of Sales</li><li>COO, Field Operations</li></ul>",
    )
    s = make_scout(state, config=scout_config(titles=["Owner", "COO", "CTO"]))
    await s._enrich_company_signals(company_id, DOMAIN, homepage_html="<html></html>")
    (company,) = company_rows(state)
    assert [s["detail"] for s in json.loads(company["signals_json"])] == ["COO, Field Operations"]


# ── The whole cycle ──


@pytest.mark.asyncio
async def test_a_cycle_logs_what_it_found_even_when_a_strategy_fails(state, monkeypatch):
    s = make_scout(state)

    async def broken():
        raise RuntimeError("search engine changed its markup")

    async def two():
        return 2

    async def nothing():
        return 0

    monkeypatch.setattr(s, "_prospect_via_hunter", broken)
    monkeypatch.setattr(s, "_prospect_via_known_companies", two)
    monkeypatch.setattr(s, "_prospect_via_hiring_boards", nothing)
    monkeypatch.setattr(s, "_prospect_via_company_discovery", two)
    await s.run()
    (action,) = rows(state, "SELECT * FROM actions")
    assert action["action_type"] == "prospect" and action["agent"] == "scout"
    assert json.loads(action["details_json"]) == {"prospects_found": 4}
