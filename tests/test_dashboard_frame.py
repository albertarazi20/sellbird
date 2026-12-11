"""The dashboard's frame: six places in a dock, every older tab still
reachable, a layout that reads its own container, and the Calendar route."""

import asyncio
import re
import shutil
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sellbird.state import StateManager
from tests.helpers.web import at_rules, elements, parse_css, rules

WEB = Path(__file__).resolve().parent.parent / "sellbird" / "web"
PLACES = ["today", "outbound", "inbound", "people", "calendar", "numbers", "setup"]
# The fifteen tabs of the sidebar this frame replaced: none may go missing.
OLD_TABS = [
    "today",
    "company",
    "outbox",
    "inboxes",
    "conversations",
    "signals",
    "discover",
    "companies",
    "prospects",
    "campaigns",
    "activity",
    "usage",
    "controls",
    "settings",
    "help",
]


def _screens() -> dict:
    """app.js's SCREENS table: each screen and the place it sits in."""
    src = (WEB / "app.js").read_text(encoding="utf-8")
    block = src.split("const SCREENS = {", 1)[1].split("};", 1)[0]
    entry = r"^\s*(\w+):\s*\{\s*place:\s*['\"](\w+)['\"]"
    return {m.group(1): m.group(2) for m in re.finditer(entry, block, re.M)}


def _sections() -> set:
    """The ids of index.html's screens: each is a div of class "section"."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    return {
        div.attrs["id"]
        for div in elements(html, "div")
        if "section" in div.classes and div.attrs.get("id")
    }


def test_the_dock_has_seven_places_and_no_sidebar():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    found = elements(html)
    assert [e.attrs.get("data-place") for e in found if "navitem" in e.classes] == PLACES
    assert "<aside" not in html
    assert not any(e.tag == "aside" or "sidebar" in e.classes for e in found)


def test_every_old_tab_is_still_a_screen_inside_one_of_the_seven_places():
    sections = _sections()
    screens = _screens()
    for tab in OLD_TABS:
        assert tab in sections, tab
        assert screens.get(tab) in PLACES, tab
    assert set(screens.values()) == set(PLACES)
    for screen in screens:  # nothing in the table points at a section that isn't there
        assert screen in sections, screen


def test_the_logo_is_the_signature_file_not_typed_text(client):
    html = client.get("/").text
    assert "<span>sellbird</span>" not in html
    assert 'class="logo"' in html
    svg = client.get("/static/sellbird-signature.svg")
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")
    assert "sellbird-signature.svg" in client.get("/static/app.css").text


def test_the_layout_sizes_to_its_own_frame():
    text = (WEB / "app.css").read_text(encoding="utf-8")
    css = parse_css(text)
    assert any(rule.declarations.get("container") == "app / inline-size" for _, rule in rules(css))
    frame_queries = [a for a in at_rules(css) if a.prelude.startswith("@container app (max-width")]
    assert len(frame_queries) >= 8
    # Window-width rules are left only for the dialog, which lives outside the frame.
    window_rules = {
        selector
        for around, rule in rules(css)
        if any(re.match(r"@media \(max-width: \d+px\)", at) for at in around)
        for selector in rule.selectors
    }
    assert window_rules <= {".modal-stats", ".provider-picks"}
    colors = text.lower()  # hex colours are case-insensitive
    assert "#1d4ed8" not in colors and "#244b62" in colors  # Pale Harbor, not the old blue


def test_a_screen_fragment_survives_and_a_token_fragment_does_not():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = r"""
const fs = require('fs'), vm = require('vm');
const run = hash => {
  const replaced = [];
  const store = {};
  global.window = {location: {hash, pathname: '/', search: '', origin: 'http://127.0.0.1:5555'}};
  global.history = {replaceState: (a, b, url) => replaced.push(url)};
  global.sessionStorage = {
    getItem: k => store[k] || null,
    setItem: (k, v) => { store[k] = v; },
    removeItem: k => delete store[k],
  };
  vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8').replace(/^const /gm, 'var '));
  return {replaced, saved: Object.keys(store).length};
};
console.log(JSON.stringify([run('#outbox'), run('#token=' + 'T'.repeat(43))]));
"""
    out = subprocess.run(
        [node, "-e", script, str(WEB / "auth.js")],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout
    import json

    screen, token = json.loads(out)
    assert screen == {"replaced": [], "saved": 0}
    assert token == {"replaced": ["/"], "saved": 1}


def _sql(db, query, params=()):
    with sqlite3.connect(db) as conn:
        conn.execute(query, params)
    conn.close()


def test_calendar_counts_each_day_by_what_is_due(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    today = datetime.now(UTC).date()

    def at(n, hour=10):
        return (today + timedelta(days=n)).isoformat() + f"T{hour:02d}:00:00"

    rows = [
        ("o1", "pending_review", at(1), None),
        ("o2", "pending_review", at(1, 8), None),
        ("o3", "approved", at(1), None),
        ("o4", "sending", at(0), None),
        ("o5", "sent", at(-1), at(0, 9)),
        ("o6", "rejected", at(1), None),
        ("o7", "approved", at(30), None),
    ]
    for i, (oid, status, send_at, sent_at) in enumerate(rows):
        _sql(
            client.db_path,
            "INSERT INTO outbox (id, prospect_id, step, to_email, status, send_at, sent_at) "
            "VALUES (?, 'p1', ?, 'a@example.com', ?, ?, ?)",
            (oid, i + 1, status, send_at, sent_at),
        )
    _sql(
        client.db_path,
        "INSERT INTO prospects (id, first_name, last_name, company, status) "
        "VALUES ('p1', 'Avery', 'Example', 'Acme', 'meeting')",
    )
    _sql(
        client.db_path,
        "INSERT INTO conversations (id, prospect_id, created_at) VALUES ('c1', 'p1', ?)",
        (at(0),),
    )

    data = client.get(f"/api/calendar?start={today.isoformat()}&days=7").json()
    assert [d["date"] for d in data["days"]] == [
        (today + timedelta(days=n)).isoformat() for n in range(7)
    ]
    first, second = data["days"][0], data["days"][1]
    assert (first["scheduled"], first["sent"], first["replies"], first["waiting"]) == (1, 1, 1, 0)
    assert (second["waiting"], second["scheduled"]) == (
        2,
        1,
    )  # rejected mail is not on the calendar
    assert second["first_waiting"].startswith(at(1, 8)[:13])  # the earliest one due
    assert sum(d["scheduled"] for d in data["days"]) == 2  # day 30 is outside the week
    assert [m["first_name"] for m in data["meetings"]] == ["Avery"]
    assert data["paused"] == ""


def test_calendar_days_follow_the_viewers_time_zone(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    _sql(
        client.db_path,
        "INSERT INTO outbox (id, to_email, status, send_at) "
        "VALUES ('o1', 'a@example.com', 'approved', '2026-03-10T23:30:00')",
    )
    utc = client.get("/api/calendar?start=2026-03-10&days=2").json()["days"]
    east = client.get("/api/calendar?start=2026-03-10&days=2&tz=120").json()["days"]
    assert [d["scheduled"] for d in utc] == [1, 0]
    assert [d["scheduled"] for d in east] == [0, 1]


def test_calendar_bounds_and_bad_dates(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    assert len(client.get("/api/calendar?days=500").json()["days"]) == 42
    assert len(client.get("/api/calendar?days=0").json()["days"]) == 1
    assert client.get("/api/calendar?start=tomorrow").status_code == 400
    assert client.get("/api/calendar?days=x").status_code == 422


def test_the_dock_names_each_place_even_when_its_words_are_hidden():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    buttons = [b for b in elements(html, "button") if "navitem" in b.classes]
    assert len(buttons) == len(PLACES)
    assert all(b.attrs.get("type") == "button" and b.attrs.get("aria-label") for b in buttons)
    # In a narrow frame the words are moved out of sight, so the label names the place.
    css = parse_css((WEB / "app.css").read_text(encoding="utf-8"))
    hidden = [
        rule.declarations.get("position")
        for around, rule in rules(css)
        if "@container app (max-width: 460px)" in around and ".navitem .lbl" in rule.selectors
    ]
    assert hidden == ["absolute"]


def test_the_old_inbox_address_still_opens_replies():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert (
        "inbox: 'conversations'" in js and "outbound: 'outbox'" in js and "inbound: 'leads'" in js
    )
