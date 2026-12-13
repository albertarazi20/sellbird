"""Three gaps a review found in the state layer, each checked against the
database itself:

- two Sellbirds starting together on an old database (the dashboard and
  ``sellbird run`` after an upgrade) must upgrade it once, not twice;
- a number shared by several people (an office line) is not texted when any
  of them opted out;
- a lead is never left without its person, so it is always answered.

Every name, address and number here is made up (example.com addresses,
555-01xx numbers)."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite
import pytest

from sellbird import consent, leads
from sellbird.config import TextingConfig
from sellbird.state import MIGRATIONS, StateManager
from sellbird.storage import BUSY_TIMEOUT_SECONDS
from tests.helpers.backend_db import add_outbox_row, add_prospect_row, schema, user_version
from tests.helpers.db import count, execute, execute_script, insert, one, rows

LATEST = len(MIGRATIONS)
PHONE = "+13035550142"
NOON_UTC = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _db_at(path: Path, version: int) -> str:
    """A database as an install at schema ``version`` left it."""
    db = str(path)
    for script in MIGRATIONS[:version]:
        execute_script(db, script)
    execute(db, f"PRAGMA user_version = {version}")
    return db


# ── Two starts at once on an old database ──


@pytest.mark.asyncio
async def test_two_starts_on_an_old_database_upgrade_it_once(tmp_path, monkeypatch):
    """The second start has read the old version when the first finishes the
    upgrade. It must not run those migrations again: v20 adds a column, so a
    second run fails with "duplicate column name: deal_value"."""
    db = _db_at(tmp_path / "old.db", 19)
    first, second = StateManager(db), StateManager(db)
    reading_done, first_done = threading.Event(), threading.Event()

    class HeldBeforeMigrating(sqlite3.Connection):
        """The second start's connection. The first time it begins a
        transaction it has already read the version; it waits there until
        the first start has finished."""

        def _hold(self, sql: str) -> None:
            if sql.lstrip().upper().startswith("BEGIN") and not reading_done.is_set():
                reading_done.set()
                first_done.wait(10)

        def execute(self, sql, *args):
            self._hold(sql)
            return super().execute(sql, *args)

        def executescript(self, script):
            self._hold(script)
            return super().executescript(script)

    @contextlib.asynccontextmanager
    async def held_connect():
        async with aiosqlite.connect(
            db, timeout=BUSY_TIMEOUT_SECONDS, factory=HeldBeforeMigrating
        ) as conn:
            yield conn

    monkeypatch.setattr(second, "_connect", held_connect)
    second_start = asyncio.create_task(second.init_db())
    assert await asyncio.to_thread(reading_done.wait, 10), "the second start never migrated"
    await first.init_db()
    first_done.set()
    try:
        await second_start
        outcome = "ok"
    except sqlite3.Error as e:
        outcome = str(e)

    assert (outcome, user_version(db)) == ("ok", LATEST)
    # The same schema as every migration run once, whole.
    assert schema(db) == schema(_db_at(tmp_path / "once.db", LATEST))


# ── A number several people share ──


def _texting_config():
    class Cfg:
        class usage:
            class quiet_hours:
                timezone = "UTC"

    Cfg.texting = TextingConfig(enabled=True)
    return Cfg


@pytest.mark.asyncio
async def test_a_shared_number_is_not_texted_when_anyone_on_it_opted_out(state):
    """Two people share an office line and the second opted out of email.
    A text checked by number alone, or for the one still in, must be refused."""
    db = state.db_path
    add_prospect_row(db, "still_in", email="pat@example.com", phone="(303) 555-0142")
    add_prospect_row(db, "opted_out", email="sam@example.com", phone=PHONE, status="opted_out")
    insert(db, "consents", id="c1", phone=PHONE, channel="sms", status="granted", source="form")
    # The set-up as stored: one line, two people, the first still in.
    assert rows(db, "SELECT id, phone, status FROM prospects ORDER BY rowid") == [
        {"id": "still_in", "phone": "(303) 555-0142", "status": "new"},
        {"id": "opted_out", "phone": PHONE, "status": "opted_out"},
    ]
    assert one(db, "SELECT phone, channel, status FROM consents") == {
        "phone": PHONE,
        "channel": "sms",
        "status": "granted",
    }

    by_number = await consent.check(
        state, _texting_config(), channel="sms", phone=PHONE, now=NOON_UTC
    )
    for_pat = await consent.check(
        state, _texting_config(), channel="sms", phone=PHONE, prospect_id="still_in", now=NOON_UTC
    )

    assert (by_number.allowed, by_number.code) == (False, consent.OPTED_OUT)
    assert (for_pat.allowed, for_pat.code) == (False, consent.OPTED_OUT)


# ── A lead and its person ──


def _fail_on(db: str, table: str, event: str) -> None:
    """The next write of this kind to ``table`` fails, as a full disk would."""
    execute(
        db,
        f"CREATE TRIGGER fail_{table} BEFORE {event} ON {table} "
        "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END",
    )


def _stop_failing(db: str, table: str) -> None:
    execute(db, f"DROP TRIGGER fail_{table}")


@pytest.mark.asyncio
async def test_a_lead_whose_person_could_not_be_saved_is_answered_when_it_comes_again(state):
    """Saving the person fails after the lead is checked for a repeat. The
    lead must not be left with no person: one like that is never answered,
    and the same notification read again would be a duplicate."""
    db = state.db_path
    lead = {"email": "dana@example.com", "name": "Dana Example", "dedup_key": "mail:msg-0101"}

    _fail_on(db, "prospects", "INSERT")
    with pytest.raises(sqlite3.DatabaseError):
        await leads.add_lead(state, None, message="Can you quote a reroof?", **lead)
    _stop_failing(db, "prospects")
    assert (count(db, "leads"), count(db, "prospects")) == (0, 0), "half a lead was left behind"

    again = await leads.add_lead(state, None, message="Can you quote a reroof?", **lead)

    assert again["success"] and not again.get("duplicate")
    stored = one(db, "SELECT id, prospect_id, email, status FROM leads")
    person = one(db, "SELECT id, email, lead_source FROM prospects")
    assert stored == {
        "id": again["lead_id"],
        "prospect_id": person["id"],
        "email": "dana@example.com",
        "status": "new",
    }
    assert person == {
        "id": again["prospect_id"],
        "email": "dana@example.com",
        "lead_source": "form",
    }
    assert count(db, "events", "type = 'lead.created'") == 1
    # It is answered: Sellbird's next cycle drafts it.
    waiting = await state.leads_waiting_for_a_draft(leads.MAX_DRAFT_TRIES)
    assert [w["id"] for w in waiting] == [again["lead_id"]]


@pytest.mark.asyncio
async def test_a_known_persons_lead_stops_their_follow_ups_even_after_a_failed_first_try(state):
    """Someone already in a cold sequence fills in a form. Stopping their
    follow-ups fails the first time; the same notification read again must
    still stop them, not be waved through as a duplicate."""
    db = state.db_path
    add_prospect_row(db, "known", email="lee@example.com", status="contacted")
    add_outbox_row(db, "cold2", "known", step=2, status="approved")
    lead = {"email": "lee@example.com", "message": "Call me.", "dedup_key": "mail:msg-0102"}

    _fail_on(db, "outbox", "UPDATE")
    with pytest.raises(sqlite3.DatabaseError):
        await leads.add_lead(state, None, **lead)
    _stop_failing(db, "outbox")
    assert count(db, "leads") == 0, "the lead was kept while their follow-ups were not stopped"

    again = await leads.add_lead(state, None, **lead)

    assert again["success"] and not again.get("duplicate") and not again["new_person"]
    assert one(db, "SELECT prospect_id FROM leads") == {"prospect_id": "known"}
    assert one(db, "SELECT status, error FROM outbox WHERE id = 'cold2'") == {
        "status": "cancelled",
        "error": "stop_on_reply",
    }
    assert one(db, "SELECT status, stage FROM prospects WHERE id = 'known'") == {
        "status": "replied",
        "stage": "talking",
    }
