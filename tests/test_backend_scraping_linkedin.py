"""LinkedIn browser automation, with a fake Playwright: no browser is ever
launched and no LinkedIn page is ever loaded. The session cookies and the
daily activity counters go to a temporary folder, never the real data/.
"""

import json
import logging
import os
import stat
from datetime import date, timedelta

import pytest

import sellbird.integrations.linkedin as li
from tests.helpers.system import hold_today, no_real_sleep, record_chmod

EMAIL = "seller@example.com"
PASSWORD = "test-password-81"
LOGIN = "https://www.linkedin.com/login"
FEED = "https://www.linkedin.com/feed/"
SEARCH = "https://www.linkedin.com/search/results/people/?keywords=Owner+roofing+contractor"
PROFILE = "https://www.linkedin.com/in/example-person-0001"
TODAY = date(2026, 12, 13)


class Element:
    def __init__(self, text="", attrs=None, children=None):
        self.text = text
        self.attrs = attrs or {}
        self.children = children or {}

    async def inner_text(self):
        return self.text

    async def get_attribute(self, name):
        return self.attrs.get(name)

    async def query_selector(self, selector):
        return self.children.get(selector)


def card(name, headline, href, location="Northvale, NC"):
    return Element(
        children={
            "a.app-aware-link": Element(attrs={"href": href}),
            "span.entity-result__title-text a span": Element(f" {name} "),
            "div.entity-result__primary-subtitle": Element(headline),
            "div.entity-result__secondary-subtitle": Element(location),
        }
    )


class Mouse:
    def __init__(self):
        self.wheels = []

    async def wheel(self, dx, dy):
        self.wheels.append((dx, dy))


class Page:
    def __init__(self, context):
        self.context = context
        self.url = "about:blank"
        self.mouse = Mouse()
        self.visits: list[str] = []
        self.filled: dict[str, str] = {}
        self.clicked: list[str] = []
        self.redirects: dict[str, str] = {}
        self.after_submit = FEED
        self.goto_error: Exception | None = None
        self.fill_error: Exception | None = None
        self.cards: dict[tuple[str, str], list] = {}
        self.elements: dict[str, Element] = {}

    async def goto(self, url, timeout=None):
        self.visits.append(url)
        if self.goto_error is not None:
            raise self.goto_error
        self.url = self.redirects.get(url, url)

    async def wait_for_load_state(self, state, timeout=None):
        return None

    async def fill(self, selector, value):
        if self.fill_error is not None:
            raise self.fill_error
        self.filled[selector] = value

    async def click(self, selector):
        self.clicked.append(selector)
        self.url = self.after_submit

    async def query_selector_all(self, selector):
        return self.cards.get((self.url, selector), [])

    async def query_selector(self, selector):
        return self.elements.get(selector)


class Context:
    def __init__(self, options):
        self.options = options
        self.added: list = []
        self.session = [{"name": "li_at", "value": "test-session", "domain": ".linkedin.com"}]
        self.page = Page(self)

    async def add_cookies(self, cookies):
        self.added.extend(cookies)

    async def cookies(self):
        return self.session

    async def new_page(self):
        return self.page


class Browser:
    def __init__(self):
        self.contexts: list[Context] = []
        self.closed = False

    async def new_context(self, **options):
        self.contexts.append(Context(options))
        return self.contexts[-1]

    async def close(self):
        self.closed = True


class Playwright:
    def __init__(self):
        self.browser = Browser()
        self.launches: list[dict] = []
        self.stopped = False
        self.chromium = self

    async def launch(self, **options):
        self.launches.append(options)
        return self.browser

    async def stop(self):
        self.stopped = True


@pytest.fixture
def pw(monkeypatch, tmp_path):
    """A fake Playwright, cookie/activity files in a temporary folder, and
    the module's day held on TODAY."""
    hold_today(monkeypatch, li, TODAY)
    monkeypatch.setattr(li, "COOKIES_PATH", tmp_path / "linkedin_cookies.json")
    monkeypatch.setattr(li, "ACTIVITY_PATH", tmp_path / "linkedin_activity.json")
    no_real_sleep(monkeypatch)
    fake = Playwright()

    class Starter:
        async def start(self):
            return fake

    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: Starter())
    return fake


@pytest.fixture
def chmods(monkeypatch):
    """Every mode set on a file, recorded on every OS."""
    return record_chmod(monkeypatch)


async def started(email=EMAIL, password=PASSWORD):
    bot = li.LinkedInAutomation(email, password)
    page = await bot.start()
    return bot, page


def activity():
    return json.loads(li.ACTIVITY_PATH.read_text())


def write_activity(day: date, search_pages=0, profile_views=0):
    li.ACTIVITY_PATH.write_text(
        json.dumps(
            {"date": day.isoformat(), "search_pages": search_pages, "profile_views": profile_views}
        )
    )


# ── Browser lifecycle and the saved session ──


@pytest.mark.asyncio
async def test_start_keeps_one_fingerprint_and_reuses_the_saved_session(pw):
    saved = [{"name": "li_at", "value": "saved-session", "domain": ".linkedin.com"}]
    li.COOKIES_PATH.write_text(json.dumps(saved))
    bot, page = await started()
    (context,) = pw.browser.contexts
    assert pw.launches == [{"headless": True}]
    assert context.options == {
        "viewport": {"width": 1280, "height": 800},
        "user_agent": li.USER_AGENT,
    }
    assert context.added == saved
    assert bot.page is page


@pytest.mark.asyncio
async def test_a_corrupt_cookie_file_does_not_stop_the_browser(pw):
    li.COOKIES_PATH.write_text("{ not json")
    _, page = await started()
    assert page is not None
    assert pw.browser.contexts[0].added == []


@pytest.mark.asyncio
async def test_stop_saves_the_session_privately_and_closes_everything(pw, chmods):
    bot, _ = await started()
    await bot.stop()
    assert json.loads(li.COOKIES_PATH.read_text()) == pw.browser.contexts[0].session
    assert chmods == [(str(li.COOKIES_PATH), 0o600)], "cookies are credentials"
    if os.name == "posix":  # where the file system keeps modes, the file really is 0600
        assert stat.S_IMODE(li.COOKIES_PATH.stat().st_mode) == 0o600
    assert pw.browser.closed and pw.stopped
    assert (bot.browser, bot.context, bot.page) == (None, None, None)


# ── Login ──


@pytest.mark.asyncio
async def test_login_without_credentials_is_refused_before_loading_linkedin(pw):
    bot, page = await started(email="", password="")
    assert await bot.login() is False
    assert page.visits == []


@pytest.mark.asyncio
async def test_an_existing_session_skips_the_login_form(pw):
    bot, page = await started()
    page.redirects[LOGIN] = FEED
    assert await bot.login() is True
    assert page.visits == [LOGIN] and page.filled == {}


@pytest.mark.asyncio
async def test_a_successful_login_fills_the_form_and_saves_the_session(pw, chmods):
    bot, page = await started()
    assert await bot.login() is True
    assert page.filled == {"#username": EMAIL, "#password": PASSWORD}
    assert page.clicked == ['button[type="submit"]']
    assert json.loads(li.COOKIES_PATH.read_text()) == pw.browser.contexts[0].session
    assert chmods == [(str(li.COOKIES_PATH), 0o600)]
    if os.name == "posix":
        assert stat.S_IMODE(li.COOKIES_PATH.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_a_security_checkpoint_is_a_failed_login(pw):
    bot, page = await started()
    page.after_submit = "https://www.linkedin.com/checkpoint/challenge/AgF2x"
    assert await bot.login() is False
    assert not li.COOKIES_PATH.exists()


@pytest.mark.asyncio
async def test_a_checkpoint_that_will_return_to_the_feed_is_still_a_failed_login(pw):
    """The checkpoint URL carries where to go afterwards; reading "feed" in
    it as a logged-in session saves a half-authenticated cookie jar."""
    bot, page = await started()
    page.after_submit = (
        "https://www.linkedin.com/checkpoint/challenge/AgF2x?session_redirect=%2Ffeed%2F"
    )
    assert await bot.login() is False
    assert not li.COOKIES_PATH.exists()


@pytest.mark.asyncio
async def test_an_unexpected_page_after_login_is_a_failed_login(pw):
    bot, page = await started()
    page.after_submit = "https://www.linkedin.com/uas/login-submit"
    assert await bot.login() is False


@pytest.mark.asyncio
async def test_a_login_page_that_will_not_load_is_a_failed_login(pw):
    bot, page = await started()
    page.goto_error = TimeoutError("navigation timed out")
    assert await bot.login() is False
    assert page.filled == {}


@pytest.mark.asyncio
async def test_login_errors_never_log_the_password(pw, caplog):
    bot, page = await started()
    page.fill_error = RuntimeError(f"could not type {PASSWORD} into #password")
    with caplog.at_level(logging.DEBUG, logger="sellbird.linkedin"):
        assert await bot.login() is False
    assert PASSWORD not in caplog.text
    assert "could not type *** into #password" in caplog.text


# ── People search ──


@pytest.mark.asyncio
async def test_search_reads_result_cards_page_by_page(pw):
    bot, page = await started()
    page.cards[(f"{SEARCH}&page=1", "div.entity-result__item")] = [
        card("Odalys Fenwright", "Owner at Fenwright Roofing", f"{PROFILE}?miniProfileUrn=x"),
        card("Company Page", "Roofing", "https://www.linkedin.com/company/fenwright-roofing"),
        Element(),  # a card with no link at all
    ]
    page.cards[(f"{SEARCH}&page=2", "li.reusable-search__result-container")] = [
        card("Ines Varga", "Owner", "https://www.linkedin.com/in/example-person-0002", location="")
    ]

    found = await bot.search_people(keywords="Owner roofing contractor", max_results=10)

    assert page.visits == [f"{SEARCH}&page=1", f"{SEARCH}&page=2", f"{SEARCH}&page=3"]
    assert found == [
        {
            "first_name": "Odalys",
            "last_name": "Fenwright",
            "title": "Owner",
            "company": "Fenwright Roofing",
            "linkedin_url": PROFILE,
            "location": "Northvale, NC",
        },
        {
            "first_name": "Ines",
            "last_name": "Varga",
            "title": "Owner",
            "company": "",
            "linkedin_url": "https://www.linkedin.com/in/example-person-0002",
            "location": "",
        },
    ]
    assert activity()["search_pages"] == 3, "every page load counts against the day"


@pytest.mark.asyncio
async def test_search_stops_at_max_results(pw):
    bot, page = await started()
    page.cards[(f"{SEARCH}&page=1", "div.entity-result__item")] = [
        card(f"Person{n} Example", "Owner", f"https://www.linkedin.com/in/example-person-1{n:03d}")
        for n in range(3)
    ]
    found = await bot.search_people(keywords="Owner roofing contractor", max_results=2)
    assert len(found) == 2 and len(page.visits) == 1


@pytest.mark.asyncio
async def test_one_query_never_pages_deeper_than_the_per_query_limit(pw):
    bot, page = await started()
    for n in range(1, 10):
        page.cards[(f"{SEARCH}&page={n}", "div.entity-result__item")] = [
            card(
                f"Person{n} Example",
                "Owner",
                f"https://www.linkedin.com/in/example-person-1{n:03d}",
            )
        ]
    found = await bot.search_people(keywords="Owner roofing contractor", max_results=100)
    assert len(page.visits) == li.MAX_SEARCH_PAGES_PER_QUERY
    assert len(found) == li.MAX_SEARCH_PAGES_PER_QUERY


@pytest.mark.asyncio
async def test_the_daily_search_cap_survives_a_restart(pw):
    write_activity(TODAY, search_pages=li.MAX_DAILY_SEARCH_PAGES)
    bot, page = await started()
    assert await bot.search_people(keywords="Owner roofing contractor") == []
    assert page.visits == []


@pytest.mark.asyncio
async def test_yesterdays_activity_does_not_count_today(pw):
    write_activity(TODAY - timedelta(days=1), search_pages=li.MAX_DAILY_SEARCH_PAGES)
    bot, page = await started()
    await bot.search_people(keywords="Owner roofing contractor")
    assert page.visits == [f"{SEARCH}&page=1"]
    assert activity() == {"date": TODAY.isoformat(), "search_pages": 1, "profile_views": 0}


@pytest.mark.asyncio
async def test_a_corrupt_activity_file_starts_the_day_at_zero(pw):
    li.ACTIVITY_PATH.write_text("[1, 2")
    bot = li.LinkedInAutomation(EMAIL, PASSWORD)
    assert bot._activity == {
        "date": TODAY.isoformat(),
        "search_pages": 0,
        "profile_views": 0,
    }


@pytest.mark.asyncio
async def test_a_search_with_no_criteria_loads_nothing(pw):
    bot, page = await started()
    assert await bot.search_people() == []
    assert page.visits == []


# ── Profiles ──


@pytest.mark.asyncio
async def test_a_profile_is_read_and_the_view_is_counted(pw):
    bot, page = await started()
    page.elements = {
        "h1": Element("Odalys Fenwright"),
        "div.text-body-medium": Element(" Owner, Fenwright Roofing "),
        "span.text-body-small.inline": Element("Northvale, NC"),
        "section.pv-about-section div.inline-show-more-text": Element("Roofs since 1998."),
    }
    got = await bot.extract_profile(PROFILE)
    assert got == {
        "first_name": "Odalys",
        "last_name": "Fenwright",
        "headline": "Owner, Fenwright Roofing",
        "location": "Northvale, NC",
        "about": "Roofs since 1998.",
        "linkedin_url": PROFILE,
    }
    assert page.visits == [PROFILE]
    assert activity()["profile_views"] == 1


@pytest.mark.asyncio
async def test_profile_views_stop_at_the_daily_cap(pw):
    write_activity(TODAY, profile_views=li.MAX_DAILY_PROFILE_VIEWS)
    bot, page = await started()
    assert await bot.extract_profile(PROFILE) is None
    assert page.visits == []
