"""Database layer: creating the schema, upgrading older ones, and carrying a
Harvey-era database over.

Older databases are built by hand: the first N migration scripts, exactly as
an install at version N ran them, then rows written with plain sqlite3. Every
database lives under pytest's tmp_path; data is invented (example.com).
"""

import contextlib
import shutil
import sqlite3
from pathlib import Path

import pytest

import sellbird.state
from sellbird import deals, legacy
from sellbird.state import MIGRATIONS, StateManager
from tests.helpers.backend_db import columns, schema, user_version
from tests.helpers.db import count, execute, execute_script, insert, one, rows, snapshot, table

LATEST = len(MIGRATIONS)


def _db_at(path: Path, version: int) -> str:
    """A database as an install at schema ``version`` left it."""
    db = str(path)
    for script in MIGRATIONS[:version]:
        execute_script(db, script)
    execute(db, f"PRAGMA user_version = {version}")
    return db


async def _fresh_schema(tmp_path: Path) -> list[tuple[str, str]]:
    fresh = StateManager(str(tmp_path / "fresh" / "fresh.db"))
    await fresh.init_db()
    return schema(fresh.db_path)


# ── A new database ──


@pytest.mark.asyncio
async def test_init_db_creates_its_folder_and_the_latest_schema(tmp_path):
    state = StateManager(str(tmp_path / "a" / "b" / "sellbird.db"))

    await state.init_db()

    assert user_version(state.db_path) == LATEST
    assert one(state.db_path, "PRAGMA journal_mode") == {"journal_mode": "wal"}
    names = {name for name, _ in schema(state.db_path)}
    assert {"prospects", "outbox", "social_posts", "trg_observations_signal_known"} <= names


@pytest.mark.asyncio
async def test_init_db_twice_changes_nothing(state):
    insert(state.db_path, "prospects", id="p1", email="pat@example.com")
    insert(state.db_path, "settings", key="sending_paused", value="1")
    before = (schema(state.db_path), snapshot(state.db_path, skip=()))

    await state.init_db()

    assert (schema(state.db_path), snapshot(state.db_path, skip=())) == before
    assert user_version(state.db_path) == LATEST


# ── Upgrading an older database ──


@pytest.mark.asyncio
async def test_a_database_from_before_versioning_is_adopted(tmp_path):
    """v1 is idempotent so a database made before PRAGMA user_version existed
    (its tables already there, version 0) adopts cleanly."""
    db = str(tmp_path / "old.db")
    execute_script(db, MIGRATIONS[0])
    insert(db, "prospects", id="p1", email="pat@example.com", status="contacted")
    assert user_version(db) == 0

    await StateManager(db).init_db()

    assert user_version(db) == LATEST
    assert one(db, "SELECT id, email, status, stage FROM prospects") == {
        "id": "p1",
        "email": "pat@example.com",
        "status": "contacted",
        "stage": "new",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("version", range(1, LATEST))
async def test_every_older_version_upgrades_keeping_its_rows(tmp_path, version):
    db = _db_at(tmp_path / "old.db", version)
    insert(db, "companies", id="co1", name="Example Plumbing", domain="plumbing.example")
    insert(db, "prospects", id="p1", company_id="co1", email="pat@example.com", first_name="Pat")
    if version >= 6:
        insert(db, "settings", key="sending_paused", value="1")
    else:
        insert(db, "actions", id="a1")

    await StateManager(db).init_db()

    assert user_version(db) == LATEST
    assert schema(db) == await _fresh_schema(tmp_path)
    assert one(db, "SELECT id, name, domain FROM companies") == {
        "id": "co1",
        "name": "Example Plumbing",
        "domain": "plumbing.example",
    }
    assert one(db, "SELECT id, company_id, email, first_name FROM prospects") == {
        "id": "p1",
        "company_id": "co1",
        "email": "pat@example.com",
        "first_name": "Pat",
    }
    if version >= 6:
        assert one(db, "SELECT value FROM settings") == {"value": "1"}
    else:
        assert count(db, "actions") == 1


@pytest.mark.asyncio
async def test_v2_normalises_addresses_and_keeps_the_earliest_duplicate(tmp_path):
    db = _db_at(tmp_path / "old.db", 1)
    insert(db, "prospects", id="first", email="  Pat@Example.COM ", title="Owner")
    insert(db, "prospects", id="dup", email="pat@example.com", title="Copy")
    insert(db, "prospects", id="li1", email="", linkedin_url="https://linkedin.example/in/sam")
    insert(db, "prospects", id="li2", email="", linkedin_url="https://linkedin.example/in/sam")
    insert(db, "prospects", id="blank1", email="")
    insert(db, "prospects", id="blank2", email="")
    insert(db, "companies", id="co1", domain="Plumbing.EXAMPLE ")
    insert(db, "companies", id="co2", domain="plumbing.example")

    await StateManager(db).init_db()

    assert rows(db, "SELECT id, email, title FROM prospects ORDER BY rowid") == [
        {"id": "first", "email": "pat@example.com", "title": "Owner"},
        {"id": "li1", "email": "", "title": ""},
        {"id": "blank1", "email": "", "title": ""},
        {"id": "blank2", "email": "", "title": ""},
    ]
    assert rows(db, "SELECT id, domain FROM companies") == [
        {"id": "co1", "domain": "plumbing.example"}
    ]


@pytest.mark.asyncio
async def test_v4_marks_every_existing_address_a_guess(tmp_path):
    db = _db_at(tmp_path / "old.db", 3)
    insert(db, "prospects", id="p1", email="pat@example.com", email_verified=1)
    insert(db, "prospects", id="p2", email="", email_verified=1)

    await StateManager(db).init_db()

    assert rows(db, "SELECT id, email_status, email_verified FROM prospects ORDER BY id") == [
        {"id": "p1", "email_status": "guess", "email_verified": 0},
        {"id": "p2", "email_status": "", "email_verified": 1},
    ]


@pytest.mark.asyncio
async def test_v10_backfills_when_each_company_was_last_profiled(tmp_path):
    db = _db_at(tmp_path / "old.db", 9)
    insert(db, "signal_codes", code="HAS_BOOKING")
    for cid in ("co1", "co2"):
        insert(db, "companies", id=cid, domain=f"{cid}.example")
    for oid, cid, collector, at in (
        ("o1", "co1", "profile", "2026-11-01 10:00:00"),
        ("o2", "co1", "profile", "2026-11-05 10:00:00"),
        ("o3", "co1", "discover", "2026-11-09 10:00:00"),
        ("o4", "co2", "discover", "2026-11-09 10:00:00"),
    ):
        insert(
            db,
            "observations",
            id=oid,
            company_id=cid,
            signal_code="HAS_BOOKING",
            collector=collector,
            observed_at=at,
        )

    await StateManager(db).init_db()

    assert rows(db, "SELECT id, profile_checked_at FROM companies ORDER BY id") == [
        {"id": "co1", "profile_checked_at": "2026-11-05 10:00:00"},
        {"id": "co2", "profile_checked_at": None},
    ]


@pytest.mark.asyncio
async def test_v11_counts_earlier_usage_as_claude(tmp_path):
    db = _db_at(tmp_path / "old.db", 10)
    insert(db, "usage_events", id="u1", input_tokens=10)
    insert(db, "usage_log", id="l1", date="2026-12-01", claude_calls=4)

    await StateManager(db).init_db()

    assert one(db, "SELECT provider, input_tokens FROM usage_events") == {
        "provider": "claude",
        "input_tokens": 10,
    }
    assert one(db, "SELECT claude_calls, codex_calls FROM usage_log") == {
        "claude_calls": 4,
        "codex_calls": 0,
    }


@pytest.mark.asyncio
async def test_v13_marks_mail_approved_before_it_was_recorded_as_earlier(tmp_path):
    db = _db_at(tmp_path / "old.db", 12)
    for oid, status in (
        ("a", "approved"),
        ("b", "sending"),
        ("c", "pending_review"),
        ("d", "sent"),
    ):
        insert(db, "outbox", id=oid, prospect_id="p1", status=status, step=ord(oid))

    await StateManager(db).init_db()

    assert rows(db, "SELECT id, status, approved_by FROM outbox ORDER BY id") == [
        {"id": "a", "status": "approved", "approved_by": "earlier"},
        {"id": "b", "status": "sending", "approved_by": "earlier"},
        {"id": "c", "status": "pending_review", "approved_by": ""},
        {"id": "d", "status": "sent", "approved_by": ""},
    ]


@pytest.mark.asyncio
async def test_v17_gives_everyone_the_stage_their_status_implies(tmp_path):
    db = _db_at(tmp_path / "old.db", 16)
    statuses = [*deals.STAGE_FOR_STATUS, "new", "queued", "contacted", "write_failed"]
    for n, status in enumerate(statuses):
        insert(db, "prospects", id=f"p{n:02d}", email=f"p{n}@example.com", status=status)

    await StateManager(db).init_db()

    got = rows(db, "SELECT status, stage, lead_source, stage_changed_at FROM prospects ORDER BY id")
    assert got == [
        {
            "status": status,
            "stage": deals.STAGE_FOR_STATUS.get(status, "new"),
            "lead_source": "cold_email",
            "stage_changed_at": None,
        }
        for status in statuses
    ]


# ── A migration that stops halfway ──


@pytest.mark.asyncio
async def test_a_migration_that_fails_halfway_leaves_nothing_behind(state, monkeypatch):
    """The comment above MIGRATIONS (sellbird/state.py) says each entry is an
    idempotent script, and init_db says it is safe to call on every startup.
    A migration that stops partway (an error, or Sellbird killed mid-upgrade)
    must leave the database as it was, so the next start can run it again;
    otherwise a half-added column makes every later start fail."""
    add_column = "ALTER TABLE settings ADD COLUMN note TEXT DEFAULT '';"
    halfway = add_column + " INSERT INTO no_such_table VALUES (1);"
    fixed = add_column + " SELECT 1;"

    monkeypatch.setattr(sellbird.state, "MIGRATIONS", [*MIGRATIONS, halfway])
    with pytest.raises(sqlite3.OperationalError):
        await state.init_db()
    left_behind = "note" in columns(state.db_path, "settings")

    monkeypatch.setattr(sellbird.state, "MIGRATIONS", [*MIGRATIONS, fixed])
    try:
        await state.init_db()
        retry = "ok"
    except sqlite3.OperationalError as e:
        retry = str(e)

    assert (left_behind, retry, user_version(state.db_path)) == (False, "ok", LATEST + 1), (
        f"half-applied column left behind: {left_behind}; the next start said: {retry!r}"
    )


# ── A Harvey-era install ──


def _harvey_install(root: Path) -> None:
    """data/harvey.db at schema v16 as Harvey left it, its newest row still
    only in the write-ahead log (Harvey stopped before a checkpoint)."""
    live = root / "live"
    live.mkdir()
    (root / "data").mkdir()
    db = live / "harvey.db"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        for script in MIGRATIONS[:16]:
            conn.executescript(script)
        conn.execute("PRAGMA user_version = 16")
        conn.execute(
            "INSERT INTO prospects (id, email, status) VALUES ('old', 'pat@example.com', 'replied')"
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute(
            "INSERT INTO prospects (id, email, status) VALUES ('new', 'sam@example.com', 'meeting')"
        )
        conn.commit()
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{db}{suffix}", root / "data" / f"harvey.db{suffix}")
        alone = root / "alone"
        alone.mkdir()
        shutil.copyfile(db, alone / "harvey.db")


@pytest.mark.asyncio
async def test_a_harvey_database_moves_over_with_its_unsaved_rows(tmp_path):
    _harvey_install(tmp_path)
    # The newest row really is only in the log: the main file alone lacks it.
    assert [r["id"] for r in table(str(tmp_path / "alone" / "harvey.db"), "prospects")] == ["old"]

    notes = legacy.migrate_files(tmp_path)

    assert "Moved data/harvey.db to data/sellbird.db." in notes
    assert "Moved data/harvey.db-wal to data/sellbird.db-wal." in notes
    db = str(tmp_path / "data" / "sellbird.db")
    await StateManager(db).init_db()
    assert user_version(db) == LATEST
    assert rows(db, "SELECT id, email, status, stage FROM prospects ORDER BY id") == [
        {"id": "new", "email": "sam@example.com", "status": "meeting", "stage": "meeting_booked"},
        {"id": "old", "email": "pat@example.com", "status": "replied", "stage": "talking"},
    ]
    assert not (tmp_path / "data" / "harvey.db").exists()
