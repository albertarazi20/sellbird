"""Database layer: companies, prospects, stages, deals, bookings.

Every test calls one write on StateManager, then reads the rows back with
plain sqlite3 (tests/helpers/backend_db.py) and checks exactly what changed
and that nothing else did. All data is invented (example.com, .example).
"""

import json
import sqlite3
from datetime import datetime

import pytest

from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from sellbird.state import (
    COMPANY_STOP_KEY,
    DEAL_NOTES_MAX,
    DEAL_TEXT_MAX,
    DEAL_VALUE_MAX,
    REVIEW_NEXT_REPLY_KEY,
    StateManager,
)
from tests.helpers.backend_db import (
    FROZEN_ISO,
    LONG_AGO,
    add_company_row,
    add_outbox_row,
    add_prospect_row,
    assert_stamped_between,
    freeze_clock,
    utcnow,
)
from tests.helpers.db import count, execute, insert, one, rows, snapshot, table

pytestmark = pytest.mark.asyncio

CREATED = datetime(2026, 3, 4, 5, 6, 7)


def _prospect(**values) -> Prospect:
    base = {
        "first_name": "Pat",
        "last_name": "Example",
        "email": "pat@example.com",
        "title": "Owner",
        "company": "Example Plumbing",
        "created_at": CREATED,
        "updated_at": CREATED,
    }
    base.update(values)
    return Prospect(**base)


# ── add_company ──


async def test_add_company_writes_every_column(state):
    company = Company(
        id="co1",
        name="Example Plumbing",
        website="https://plumbing.example",
        description="Pipes and drains.",
        industry="plumbing",
        company_size="1-10",
        location="Springfield",
        phone="+13035550100",
        source="osm",
        source_url="https://map.example/node/1",
        external_id="osm:node/1",
        notes="found on a map",
        tech_stack=["WordPress"],
        signals=[{"type": "hiring", "detail": "plumber"}],
        created_at=CREATED,
        updated_at=CREATED,
    )
    # Assigned after construction, so only add_company itself can normalise it.
    company.domain = "  Plumbing.EXAMPLE "

    assert await state.add_company(company) == "co1"

    row = one(state.db_path, "SELECT * FROM companies")
    assert row == {
        "id": "co1",
        "name": "Example Plumbing",
        "domain": "plumbing.example",
        "website": "https://plumbing.example",
        "description": "Pipes and drains.",
        "industry": "plumbing",
        "company_size": "1-10",
        "location": "Springfield",
        "source": "osm",
        "source_url": "https://map.example/node/1",
        "notes": "found on a map",
        "created_at": CREATED.isoformat(),
        "updated_at": CREATED.isoformat(),
        "tech_stack_json": '["WordPress"]',
        "signals_json": '[{"type": "hiring", "detail": "plumber"}]',
        "external_id": "osm:node/1",
        "phone": "+13035550100",
        "prospects_checked_at": None,
        "profile_checked_at": None,
    }


async def test_add_company_without_id_generates_one(state):
    new_id = await state.add_company(Company(name="No Id", domain="noid.example"))

    assert len(new_id) == 12
    assert one(state.db_path, "SELECT id FROM companies WHERE domain = 'noid.example'") == {
        "id": new_id
    }


async def test_add_company_same_domain_returns_the_first_and_leaves_it(state):
    first = await state.add_company(Company(id="co1", name="First", domain="same.example"))
    before = table(state.db_path, "companies")

    again = Company(id="co2", name="Second", website="https://other.example")
    again.domain = " SAME.example"
    assert await state.add_company(again) == first

    assert table(state.db_path, "companies") == before


async def test_add_company_dedups_on_external_id_when_there_is_no_domain(state):
    first = await state.add_company(Company(id="co1", name="Van Trade", external_id="osm:node/7"))
    before = table(state.db_path, "companies")

    assert (
        await state.add_company(Company(id="co2", name="Van Trade again", external_id="osm:node/7"))
        == first
    )
    assert table(state.db_path, "companies") == before


async def test_add_company_same_external_id_on_another_domain_returns_the_first(state):
    first = await state.add_company(
        Company(id="co1", name="A", domain="a.example", external_id="osm:node/9")
    )
    before = table(state.db_path, "companies")

    assert (
        await state.add_company(
            Company(id="co2", name="B", domain="b.example", external_id="osm:node/9")
        )
        == first
    )
    assert table(state.db_path, "companies") == before


async def test_add_company_with_neither_domain_nor_external_id_is_never_merged(state):
    await state.add_company(Company(id="co1", name="Nameless"))
    await state.add_company(Company(id="co2", name="Nameless"))

    assert [r["id"] for r in table(state.db_path, "companies")] == ["co1", "co2"]


# ── update_company_signals ──


async def test_update_company_signals_merges_and_dedups(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_company_row(
        state.db_path,
        "co1",
        tech_stack_json='["WordPress"]',
        signals_json='[{"type": "hiring", "detail": "plumber"}]',
    )
    add_company_row(state.db_path, "co2", tech_stack_json='["Shopify"]')
    other = table(state.db_path, "companies")[1]

    await state.update_company_signals(
        "co1",
        tech_stack=["WordPress", "HubSpot"],
        new_signals=[
            {"type": "hiring", "detail": "plumber"},
            {"type": "hiring", "detail": "office manager"},
            "not a signal",
            {"type": "hiring", "detail": "office manager"},
        ],
    )

    row = one(state.db_path, "SELECT * FROM companies WHERE id = 'co1'")
    assert json.loads(row["tech_stack_json"]) == ["WordPress", "HubSpot"]
    assert json.loads(row["signals_json"]) == [
        {"type": "hiring", "detail": "plumber"},
        {"type": "hiring", "detail": "office manager"},
    ]
    assert row["updated_at"] == FROZEN_ISO
    assert table(state.db_path, "companies")[1] == other


async def test_update_company_signals_replaces_corrupt_json(state):
    add_company_row(state.db_path, "co1", tech_stack_json="{not json", signals_json='{"a": 1}')

    await state.update_company_signals("co1", tech_stack=["HubSpot"], new_signals=[])

    row = one(state.db_path, "SELECT tech_stack_json, signals_json FROM companies")
    assert row == {"tech_stack_json": '["HubSpot"]', "signals_json": "[]"}


async def test_update_company_signals_for_nobody_writes_nothing(state):
    add_company_row(state.db_path, "co1")
    before = table(state.db_path, "companies")

    await state.update_company_signals("missing", tech_stack=["HubSpot"])

    assert table(state.db_path, "companies") == before


# ── add_prospect ──


async def test_add_prospect_writes_the_row_and_its_event(state, monkeypatch):
    freeze_clock(monkeypatch)
    p = _prospect(
        id="p1",
        company_id="co1",
        email_verified=True,
        email_status="verified",
        phone="+13035550101",
        linkedin_url=" https://linkedin.example/in/pat ",
        seniority="c_suite",
        department="ops",
        source="site",
        source_url="https://plumbing.example/team",
        score=7,
        personalization_notes="Runs two vans.",
        industry="plumbing",
        company_size="1-10",
    )
    p.email = "  Pat@Example.COM "

    assert await state.add_prospect(p) == "p1"

    row = one(state.db_path, "SELECT * FROM prospects")
    assert row == {
        "id": "p1",
        "company_id": "co1",
        "first_name": "Pat",
        "last_name": "Example",
        "email": "pat@example.com",
        "email_verified": 1,
        "phone": "+13035550101",
        "phone_verified": 0,
        "linkedin_url": "https://linkedin.example/in/pat",
        "title": "Owner",
        "seniority": "c_suite",
        "department": "ops",
        "source": "site",
        "source_url": "https://plumbing.example/team",
        "status": "new",
        "score": 7,
        "personalization_notes": "Runs two vans.",
        "company": "Example Plumbing",
        "industry": "plumbing",
        "company_size": "1-10",
        "created_at": CREATED.isoformat(),
        "updated_at": CREATED.isoformat(),
        "email_status": "verified",
        "timezone": "",
        "stage": "new",
        "stage_changed_at": None,
        "lead_source": "cold_email",
        "deal_value": 0,
        "next_step": "",
        "deal_notes": "",
    }
    event = one(state.db_path, "SELECT * FROM events")
    assert event["type"] == "lead.created"
    assert event["id"].startswith("evt_") and len(event["id"]) == 16
    assert event["created_at"] == FROZEN_ISO
    assert json.loads(event["payload_json"]) == {
        "person": {
            "id": "p1",
            "email": "pat@example.com",
            "name": "Pat Example",
            "title": "Owner",
            "company": "Example Plumbing",
            "stage": "new",
            "source": "cold_email",
        },
        "found_via": "site",
    }


@pytest.mark.parametrize(("given", "stored"), [("form", "form"), ("billboard", "other")])
async def test_add_prospect_stores_where_they_came_from(state, given, stored):
    await state.add_prospect(_prospect(id="p1"), lead_source=given)

    assert one(state.db_path, "SELECT lead_source FROM prospects") == {"lead_source": stored}
    payload = json.loads(one(state.db_path, "SELECT payload_json FROM events")["payload_json"])
    assert payload["person"]["source"] == stored


async def test_add_prospect_same_email_returns_the_first_without_a_second_event(state):
    first = await state.add_prospect(_prospect(id="p1", title="Owner"))
    before = snapshot(state.db_path)

    again = _prospect(id="p2", title="Someone else")
    again.email = " PAT@example.com"
    assert await state.add_prospect(again, lead_source="form") == first

    assert snapshot(state.db_path) == before


async def test_add_prospect_same_linkedin_returns_the_first(state):
    first = await state.add_prospect(
        _prospect(id="p1", email="", linkedin_url="https://linkedin.example/in/pat")
    )
    before = snapshot(state.db_path)

    again = _prospect(id="p2", email="")
    again.linkedin_url = "  https://linkedin.example/in/pat "
    assert await state.add_prospect(again) == first

    assert snapshot(state.db_path) == before


async def test_add_prospect_and_its_event_are_one_write(state, monkeypatch):
    """docs/events.md: an event is recorded in the same write as the change."""

    async def boom(db, event_type, data):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(StateManager, "_insert_event", staticmethod(boom))

    with pytest.raises(sqlite3.OperationalError):
        await state.add_prospect(_prospect(id="p1"), lead_source="form")

    assert count(state.db_path, "prospects") == 0
    assert count(state.db_path, "events") == 0


# ── set_prospect_timezone, update_prospect_status, queue_prospect_if_unsent ──


async def test_set_prospect_timezone_leaves_updated_at_alone(state):
    add_prospect_row(state.db_path, "p1")
    add_prospect_row(state.db_path, "p2")

    await state.set_prospect_timezone("p1", "Europe/Oslo")

    got = rows(state.db_path, "SELECT id, timezone, updated_at FROM prospects ORDER BY id")
    assert got == [
        {"id": "p1", "timezone": "Europe/Oslo", "updated_at": LONG_AGO},
        {"id": "p2", "timezone": "", "updated_at": LONG_AGO},
    ]


async def test_update_prospect_status_writes_status_and_moves_the_stage(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_prospect_row(state.db_path, "p1", status="contacted")
    add_prospect_row(state.db_path, "p2", status="contacted")
    other = one(state.db_path, "SELECT * FROM prospects WHERE id = 'p2'")

    await state.update_prospect_status("p1", "replied")

    row = one(state.db_path, "SELECT status, stage, updated_at FROM prospects WHERE id = 'p1'")
    assert row == {"status": "replied", "stage": "talking", "updated_at": FROZEN_ISO}
    moves = rows(state.db_path, "SELECT prospect_id, from_stage, to_stage FROM stage_events")
    assert moves == [{"prospect_id": "p1", "from_stage": "new", "to_stage": "talking"}]
    assert one(state.db_path, "SELECT * FROM prospects WHERE id = 'p2'") == other


async def test_update_prospect_status_never_moves_anyone_off_opted_out(state):
    add_prospect_row(state.db_path, "p1", status="opted_out", stage="lost")

    for status in ("new", "queued", "contacted", "replied", "meeting"):
        await state.update_prospect_status("p1", status)

    row = one(state.db_path, "SELECT status, stage, updated_at FROM prospects")
    assert row == {"status": "opted_out", "stage": "lost", "updated_at": LONG_AGO}
    assert count(state.db_path, "stage_events") == 0


async def test_update_prospect_status_keeps_a_booked_meeting_over_a_later_reply(state):
    add_prospect_row(state.db_path, "p1", status="meeting", stage="meeting_booked")

    await state.update_prospect_status("p1", "replied")

    row = one(state.db_path, "SELECT status, stage, updated_at FROM prospects")
    assert row == {"status": "meeting", "stage": "meeting_booked", "updated_at": LONG_AGO}


async def test_update_prospect_status_meeting_can_still_be_lost(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_prospect_row(state.db_path, "p1", status="meeting", stage="meeting_booked")

    await state.update_prospect_status("p1", "not_interested")

    row = one(state.db_path, "SELECT status, stage, updated_at FROM prospects")
    assert row == {"status": "not_interested", "stage": "lost", "updated_at": FROZEN_ISO}


async def test_update_prospect_status_for_nobody_writes_nothing(state):
    add_prospect_row(state.db_path, "p1")
    before = snapshot(state.db_path)

    await state.update_prospect_status("missing", "replied")

    assert snapshot(state.db_path) == before


async def test_queue_prospect_if_unsent_only_moves_new_or_queued(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_prospect_row(state.db_path, "p1", status="new")
    add_prospect_row(state.db_path, "p2", status="contacted")

    assert await state.queue_prospect_if_unsent("p1") is True
    assert await state.queue_prospect_if_unsent("p2") is False
    assert await state.queue_prospect_if_unsent("missing") is False

    got = rows(state.db_path, "SELECT id, status, updated_at FROM prospects ORDER BY id")
    assert got == [
        {"id": "p1", "status": "queued", "updated_at": FROZEN_ISO},
        {"id": "p2", "status": "contacted", "updated_at": LONG_AGO},
    ]


# ── update_prospect_email, save_email_pattern ──


@pytest.mark.parametrize(("status", "verified"), [("verified", 1), ("risky", 0), ("invalid", 0)])
async def test_update_prospect_email_writes_address_status_and_flag(
    state, monkeypatch, status, verified
):
    freeze_clock(monkeypatch)
    add_prospect_row(state.db_path, "p1", email="old@example.com", email_verified=1)
    add_prospect_row(state.db_path, "p2")
    other = one(state.db_path, "SELECT * FROM prospects WHERE id = 'p2'")

    await state.update_prospect_email("p1", "  New@Example.COM ", status)

    row = one(
        state.db_path,
        "SELECT email, email_status, email_verified, updated_at FROM prospects WHERE id = 'p1'",
    )
    assert row == {
        "email": "new@example.com",
        "email_status": status,
        "email_verified": verified,
        "updated_at": FROZEN_ISO,
    }
    assert one(state.db_path, "SELECT * FROM prospects WHERE id = 'p2'") == other


async def test_update_prospect_email_to_someone_elses_address_is_refused(state):
    add_prospect_row(state.db_path, "p1", email="pat@example.com")
    add_prospect_row(state.db_path, "p2", email="sam@example.com")
    before = table(state.db_path, "prospects")

    with pytest.raises(sqlite3.IntegrityError):
        await state.update_prospect_email("p2", "PAT@example.com", "verified")

    assert table(state.db_path, "prospects") == before


async def test_save_email_pattern_inserts_then_only_upgrades(state):
    before = utcnow()
    await state.save_email_pattern(
        " Plumbing.EXAMPLE ", pattern="{first}", source="site_address", confidence=0.6
    )
    row = one(state.db_path, "SELECT * FROM email_patterns")
    assert_stamped_between(row.pop("updated_at"), before, utcnow())
    assert row == {
        "domain": "plumbing.example",
        "pattern": "{first}",
        "source": "site_address",
        "confidence": 0.6,
        "mx_type": "",
        "is_catch_all": -1,
    }

    # Weaker evidence: the pattern stays, but the mailbox facts refresh.
    await state.save_email_pattern(
        "plumbing.example", pattern="{f}{last}", source="guess", confidence=0.2, mx_type="google"
    )
    # A catch-all finding alone carries no pattern and must not wipe it.
    await state.save_email_pattern("plumbing.example", mx_type="", is_catch_all=1)
    row = one(state.db_path, "SELECT * FROM email_patterns")
    assert {k: row[k] for k in ("pattern", "source", "confidence", "mx_type", "is_catch_all")} == {
        "pattern": "{first}",
        "source": "site_address",
        "confidence": 0.6,
        "mx_type": "google",
        "is_catch_all": 1,
    }

    # Equal or stronger evidence replaces it.
    await state.save_email_pattern(
        "plumbing.example", pattern="{first}.{last}", source="hunter", confidence=0.9
    )
    row = one(state.db_path, "SELECT * FROM email_patterns")
    assert {k: row[k] for k in ("pattern", "source", "confidence", "mx_type", "is_catch_all")} == {
        "pattern": "{first}.{last}",
        "source": "hunter",
        "confidence": 0.9,
        "mx_type": "google",
        "is_catch_all": 1,
    }


async def test_save_email_pattern_without_a_domain_writes_nothing(state):
    await state.save_email_pattern("   ", pattern="{first}", confidence=1.0)

    assert count(state.db_path, "email_patterns") == 0


# ── Company rotation, rename ──


async def test_mark_company_profiled_and_prospects_checked_stamp_only_that_company(state):
    add_company_row(state.db_path, "co1")
    add_company_row(state.db_path, "co2")
    other = one(state.db_path, "SELECT * FROM companies WHERE id = 'co2'")

    before = utcnow()
    await state.mark_company_profiled("co1")
    profiled = one(state.db_path, "SELECT * FROM companies WHERE id = 'co1'")
    assert profiled["prospects_checked_at"] is None
    assert_stamped_between(profiled["profile_checked_at"], before, utcnow())
    assert_stamped_between(profiled["updated_at"], before, utcnow())

    await state.mark_prospects_checked("co1")
    checked = one(state.db_path, "SELECT * FROM companies WHERE id = 'co1'")
    assert checked["profile_checked_at"] == profiled["profile_checked_at"]
    assert_stamped_between(checked["prospects_checked_at"], before, utcnow())

    assert one(state.db_path, "SELECT * FROM companies WHERE id = 'co2'") == other


async def test_companies_needing_prospects_rotates_through_the_backlog(state):
    add_company_row(state.db_path, "never", industry="plumbing")
    add_company_row(state.db_path, "stale")
    execute(
        state.db_path,
        "UPDATE companies SET prospects_checked_at = datetime('now', '-20 days') "
        "WHERE id = 'stale'",
    )
    add_company_row(state.db_path, "recent")
    await state.mark_prospects_checked("recent")
    add_company_row(state.db_path, "staffed")
    add_prospect_row(state.db_path, "p1", company_id="staffed")
    add_company_row(state.db_path, "nosite", domain="")

    found = await state.companies_needing_prospects(limit=10, stale_days=14)

    assert found == [
        {"id": "never", "name": "Company never", "domain": "never.example", "industry": "plumbing"},
        {"id": "stale", "name": "Company stale", "domain": "stale.example", "industry": ""},
    ]
    assert [c["id"] for c in await state.companies_needing_prospects(limit=1)] == ["never"]


async def test_rename_company_renames_its_prospects_copy_too(state):
    add_company_row(state.db_path, "co1", name="Old Name")
    add_company_row(state.db_path, "co2", name="Other")
    add_prospect_row(state.db_path, "p1", company_id="co1", company="Old Name")
    add_prospect_row(state.db_path, "p2", company_id="co2", company="Other")
    untouched = {
        "co2": one(state.db_path, "SELECT * FROM companies WHERE id = 'co2'"),
        "p2": one(state.db_path, "SELECT * FROM prospects WHERE id = 'p2'"),
    }

    before = utcnow()
    await state.rename_company("co1", "Example Drains")

    company = one(state.db_path, "SELECT name, updated_at FROM companies WHERE id = 'co1'")
    person = one(state.db_path, "SELECT company, updated_at FROM prospects WHERE id = 'p1'")
    assert company["name"] == "Example Drains"
    assert person["company"] == "Example Drains"
    assert_stamped_between(company["updated_at"], before, utcnow())
    assert_stamped_between(person["updated_at"], before, utcnow())
    assert one(state.db_path, "SELECT * FROM companies WHERE id = 'co2'") == untouched["co2"]
    assert one(state.db_path, "SELECT * FROM prospects WHERE id = 'p2'") == untouched["p2"]


@pytest.mark.parametrize(
    ("method", "status"), [("retry_write_failed", "write_failed"), ("retry_no_tip", "no_tip")]
)
async def test_retries_put_only_that_status_back_to_new(state, monkeypatch, method, status):
    freeze_clock(monkeypatch)
    add_prospect_row(state.db_path, "p1", status=status)
    add_prospect_row(state.db_path, "p2", status=status)
    add_prospect_row(state.db_path, "p3", status="contacted")

    assert await getattr(state, method)() == 2

    got = rows(state.db_path, "SELECT id, status, updated_at FROM prospects ORDER BY id")
    assert got == [
        {"id": "p1", "status": "new", "updated_at": FROZEN_ISO},
        {"id": "p2", "status": "new", "updated_at": FROZEN_ISO},
        {"id": "p3", "status": "contacted", "updated_at": LONG_AGO},
    ]
    assert await getattr(state, method)() == 0


# ── set_lead_source, set_stage, set_deal ──


@pytest.mark.parametrize(
    ("given", "stored"), [("Referral", "referral"), ("", "cold_email"), ("fax", "other")]
)
async def test_set_lead_source_writes_the_cleaned_source(state, monkeypatch, given, stored):
    freeze_clock(monkeypatch)
    add_prospect_row(state.db_path, "p1")
    add_prospect_row(state.db_path, "p2", lead_source="import")

    assert await state.set_lead_source("p1", given) == stored

    got = rows(state.db_path, "SELECT id, lead_source, updated_at FROM prospects ORDER BY id")
    assert got == [
        {"id": "p1", "lead_source": stored, "updated_at": FROZEN_ISO},
        {"id": "p2", "lead_source": "import", "updated_at": LONG_AGO},
    ]


async def test_set_stage_by_hand_writes_person_history_log_and_event(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_prospect_row(state.db_path, "p1", company="Example Plumbing", lead_source="form")
    add_prospect_row(state.db_path, "p2")
    other = one(state.db_path, "SELECT * FROM prospects WHERE id = 'p2'")
    reason = "x" * 400

    change = await state.set_stage("p1", "Won", by="you", reason=reason, manual=True)

    assert change["from"] == "new" and change["to"] == "won"
    row = one(
        state.db_path, "SELECT stage, stage_changed_at, updated_at FROM prospects WHERE id = 'p1'"
    )
    assert row == {"stage": "won", "stage_changed_at": FROZEN_ISO, "updated_at": FROZEN_ISO}
    move = one(state.db_path, "SELECT * FROM stage_events")
    assert {k: move[k] for k in ("prospect_id", "from_stage", "to_stage", "changed_by")} == {
        "prospect_id": "p1",
        "from_stage": "new",
        "to_stage": "won",
        "changed_by": "you",
    }
    assert move["reason"] == "x" * 300
    action = one(state.db_path, "SELECT action_type, agent, details_json FROM actions")
    assert action["action_type"] == "stage_change" and action["agent"] == "user"
    assert json.loads(action["details_json"]) == {
        "prospect_id": "p1",
        "prospect_email": "p1@example.com",
        "from": "new",
        "to": "won",
        "by": "you",
        "reason": "x" * 300,
    }
    event = one(state.db_path, "SELECT type, payload_json, created_at FROM events")
    assert event["type"] == "stage.changed" and event["created_at"] == FROZEN_ISO
    assert json.loads(event["payload_json"]) == {
        "person": {
            "id": "p1",
            "email": "p1@example.com",
            "name": "Pat Example",
            "company": "Example Plumbing",
            "stage": "won",
            "source": "form",
        },
        "from": "new",
        "to": "won",
        "by": "you",
        "reason": "x" * 300,
    }
    assert one(state.db_path, "SELECT * FROM prospects WHERE id = 'p2'") == other


async def test_set_stage_automatic_move_is_logged_as_main(state):
    add_prospect_row(state.db_path, "p1")

    await state.set_stage("p1", "talking", reason="replied")

    assert one(state.db_path, "SELECT agent FROM actions") == {"agent": "main"}
    assert one(state.db_path, "SELECT changed_by FROM stage_events") == {"changed_by": "sellbird"}


@pytest.mark.parametrize(
    ("current", "target", "manual"),
    [
        ("new", "not a stage", True),  # unknown stage
        ("talking", "talking", True),  # no change
        ("meeting_booked", "talking", False),  # Sellbird never goes backwards
        ("lost", "talking", False),  # nor leaves lost
        ("talking", "proposal", False),  # nor claims a proposal
        ("talking", "won", False),  # or a win
    ],
)
async def test_set_stage_refusals_write_nothing(state, current, target, manual):
    add_prospect_row(state.db_path, "p1", stage=current)
    before = snapshot(state.db_path)

    assert await state.set_stage("p1", target, manual=manual) is None

    assert snapshot(state.db_path) == before


async def test_set_stage_for_nobody_writes_nothing(state):
    assert await state.set_stage("missing", "won", manual=True) is None

    assert count(state.db_path, "stage_events") == 0
    assert count(state.db_path, "actions") == 0
    assert count(state.db_path, "events") == 0


async def test_set_deal_clamps_trims_and_writes_only_what_is_given(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_prospect_row(state.db_path, "p1", next_step="Call back", deal_notes="Keep")
    add_prospect_row(state.db_path, "p2")
    other = one(state.db_path, "SELECT * FROM prospects WHERE id = 'p2'")

    got = await state.set_deal("p1", value=DEAL_VALUE_MAX + 5)
    assert got == {"value": DEAL_VALUE_MAX, "next_step": "Call back", "notes": "Keep"}
    row = one(
        state.db_path,
        "SELECT deal_value, next_step, deal_notes, updated_at FROM prospects WHERE id = 'p1'",
    )
    assert row == {
        "deal_value": DEAL_VALUE_MAX,
        "next_step": "Call back",
        "deal_notes": "Keep",
        "updated_at": FROZEN_ISO,
    }

    await state.set_deal(
        "p1", value=-3, next_step="  " + "s" * (DEAL_TEXT_MAX + 50), notes="n" * 5000
    )
    row = one(
        state.db_path, "SELECT deal_value, next_step, deal_notes FROM prospects WHERE id = 'p1'"
    )
    assert row == {
        "deal_value": 0,
        "next_step": "s" * DEAL_TEXT_MAX,
        "deal_notes": "n" * DEAL_NOTES_MAX,
    }
    assert one(state.db_path, "SELECT * FROM prospects WHERE id = 'p2'") == other


async def test_set_deal_with_nothing_to_change_writes_nothing(state):
    add_prospect_row(state.db_path, "p1", deal_value=500)
    before = table(state.db_path, "prospects")

    assert await state.set_deal("p1") == {"value": 500, "next_step": "", "notes": ""}
    assert await state.set_deal("missing", value=10) is None

    assert table(state.db_path, "prospects") == before


# ── record_booking ──


def _company_with_two(db_path: str) -> None:
    add_company_row(db_path, "co1", domain="plumbing.example")
    add_prospect_row(
        db_path, "p1", company_id="co1", email="pat@plumbing.example", status="replied"
    )
    add_prospect_row(
        db_path, "p2", company_id="co1", email="sam@plumbing.example", first_name="Sam"
    )


async def test_record_booking_writes_meeting_log_and_company_stop(state, monkeypatch):
    freeze_clock(monkeypatch)
    _company_with_two(state.db_path)

    before = utcnow()
    meeting = await state.record_booking(
        "p1", starts_at="2026-12-20T15:00:00", note="n" * 600, by="you"
    )

    row = one(state.db_path, "SELECT * FROM meetings")
    assert_stamped_between(row.pop("created_at"), before, utcnow())
    assert row == {
        "id": meeting["id"],
        "prospect_id": "p1",
        "starts_at": "2026-12-20T15:00:00",
        "note": "n" * 500,
        "recorded_by": "you",
        "status": "booked",
    }
    action = one(
        state.db_path,
        "SELECT agent, details_json FROM actions WHERE action_type = 'meeting_booked'",
    )
    assert action["agent"] == "user"
    assert json.loads(action["details_json"]) == {
        "prospect_id": "p1",
        "meeting_id": meeting["id"],
        "starts_at": "2026-12-20T15:00:00",
        "cancelled": 0,
        "by": "you",
    }
    stop = one(state.db_path, "SELECT * FROM settings WHERE key = ?", (COMPANY_STOP_KEY + "p1",))
    assert stop == {
        "key": COMPANY_STOP_KEY + "p1",
        "value": "Pat Example",
        "updated_at": FROZEN_ISO,
    }
    person = one(state.db_path, "SELECT status, updated_at FROM prospects WHERE id = 'p1'")
    assert person == {"status": "meeting", "updated_at": FROZEN_ISO}
    colleague = one(state.db_path, "SELECT status, stage FROM prospects WHERE id = 'p2'")
    assert colleague == {"status": "new", "stage": "new"}


async def test_record_booking_by_sellbird_is_logged_by_the_handler(state):
    _company_with_two(state.db_path)

    await state.record_booking("p1", starts_at="", by="sellbird")

    assert one(state.db_path, "SELECT starts_at, recorded_by FROM meetings") == {
        "starts_at": None,
        "recorded_by": "sellbird",
    }
    action = one(
        state.db_path,
        "SELECT agent, details_json FROM actions WHERE action_type = 'meeting_booked'",
    )
    assert action["agent"] == "handler"
    assert json.loads(action["details_json"])["starts_at"] == ""
    assert one(state.db_path, "SELECT agent FROM actions WHERE action_type = 'stage_change'") == {
        "agent": "main"
    }


async def test_record_booking_for_an_opted_out_person_writes_nothing(state):
    _company_with_two(state.db_path)
    execute(state.db_path, "UPDATE prospects SET status = 'opted_out' WHERE id = 'p1'")
    add_outbox_row(state.db_path, "o1", "p2", to_email="sam@plumbing.example")
    before = snapshot(state.db_path)

    assert await state.record_booking("p1", note="should not stick") is None
    assert await state.record_booking("missing") is None

    assert snapshot(state.db_path) == before


async def test_record_booking_that_fails_partway_leaves_no_meeting_behind(state, monkeypatch):
    """docs/events.md: every event is recorded in the same write as the change
    it describes. A booking whose follow-up writes fail (here the database is
    locked when queued emails are cancelled) must not leave a booked meeting
    that nothing announced and that left the person's status untouched."""
    _company_with_two(state.db_path)
    add_outbox_row(state.db_path, "o1", "p1", to_email="pat@plumbing.example")

    async def locked(prospect_id, reason="stop_on_reply"):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(state, "cancel_pending_outbox_for_prospect", locked)

    with pytest.raises(sqlite3.OperationalError):
        await state.record_booking("p1", starts_at="2026-12-20T15:00:00", by="you")

    booked = count(state.db_path, "meetings")
    announced = count(state.db_path, "events", "type = 'meeting.booked'")
    status = one(state.db_path, "SELECT status FROM prospects WHERE id = 'p1'")["status"]
    assert (booked, announced, status) == (0, 0, "replied"), (
        f"{booked} meeting row(s) committed, {announced} meeting.booked event(s), "
        f"person still {status!r}"
    )


# ── undo_opt_out ──


async def test_undo_opt_out_writes_status_flag_log_and_lifts_only_the_opt_out(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_prospect_row(state.db_path, "p1", status="opted_out", stage="lost")
    insert(
        state.db_path,
        "suppressions",
        id="s1",
        kind="address",
        value="p1@example.com",
        reason="opted_out",
    )
    insert(
        state.db_path, "suppressions", id="s2", kind="domain", value="example.com", reason="manual"
    )
    add_prospect_row(state.db_path, "p2", status="opted_out")
    insert(
        state.db_path,
        "suppressions",
        id="s3",
        kind="address",
        value="p2@example.com",
        reason="opted_out",
    )

    before = utcnow()
    assert await state.undo_opt_out("p1", {"by": "you", "why": "asked to resume"}) is True

    person = one(state.db_path, "SELECT status, stage, updated_at FROM prospects WHERE id = 'p1'")
    assert person == {"status": "replied", "stage": "talking", "updated_at": FROZEN_ISO}
    assert [r["id"] for r in table(state.db_path, "suppressions")] == ["s2", "s3"]
    flag = one(state.db_path, "SELECT * FROM settings")
    assert flag["key"] == REVIEW_NEXT_REPLY_KEY + "p1" and flag["value"] == "1"
    assert_stamped_between(flag["updated_at"], before, utcnow())
    undo = one(
        state.db_path,
        "SELECT agent, details_json FROM actions WHERE action_type = 'opt_out_undone'",
    )
    assert undo["agent"] == "dashboard"
    assert json.loads(undo["details_json"]) == {
        "prospect_id": "p1",
        "by": "you",
        "why": "asked to resume",
    }
    assert one(state.db_path, "SELECT status FROM prospects WHERE id = 'p2'") == {
        "status": "opted_out"
    }


@pytest.mark.parametrize("status", ["new", "replied", "meeting"])
async def test_undo_opt_out_for_someone_not_opted_out_writes_nothing(state, status):
    add_prospect_row(state.db_path, "p1", status=status)
    before = snapshot(state.db_path)

    assert await state.undo_opt_out("p1") is False
    assert await state.undo_opt_out("missing") is False

    assert snapshot(state.db_path) == before
