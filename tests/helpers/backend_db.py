"""Seeding, schema reads and a frozen clock for the database-layer tests
(tests/test_backend_db*.py).

A test of anything that writes reads the row back itself, with plain SQL on
the database file (tests/helpers/db.py), rather than through the method's own
getters. Seeding goes the same way, so a test of one write never leans on
another write.

Every name, address and company here is invented (example.com and the
.example / .test domains).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import sellbird.state
from tests.helpers.db import insert, rows, scalar

# One fixed instant for tests that pin sellbird.state's clock.
FROZEN = datetime(2026, 12, 13, 9, 30, 15, 123456)
FROZEN_ISO = FROZEN.isoformat()
# A time well before any test runs, for rows that must not be touched.
LONG_AGO = "2026-01-02T03:04:05"


def utcnow() -> datetime:
    """Naive UTC now, as Sellbird stores times."""
    return datetime.now(UTC).replace(tzinfo=None)


def freeze_clock(monkeypatch, when: datetime = FROZEN) -> datetime:
    """Every time sellbird.state writes from its own clock becomes ``when``.
    Times SQLite writes itself (CURRENT_TIMESTAMP) are not affected."""
    monkeypatch.setattr(sellbird.state, "_utcnow", lambda: when)
    return when


# ── The schema ──


def columns(db_path: str, name: str) -> list[str]:
    return [r["name"] for r in rows(db_path, f"PRAGMA table_info({name})")]


def user_version(db_path: str) -> int:
    return scalar(db_path, "PRAGMA user_version")


def schema(db_path: str) -> list[tuple[str, str]]:
    """Every table, index and trigger, as (name, sql)."""
    return [
        (r["name"], r["sql"])
        for r in rows(
            db_path, "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name"
        )
    ]


# ── Stored times ──


def stamp(value: Any) -> datetime:
    """A stored time as a naive datetime, in either form the schema holds:
    Python's isoformat ('2026-12-13T09:30:15.123456') or SQLite's
    CURRENT_TIMESTAMP ('2026-12-13 09:30:15')."""
    assert value, "expected a time, found none"
    return datetime.fromisoformat(str(value))


def assert_stamped_between(value: Any, before: datetime, after: datetime) -> None:
    """``value`` was written between ``before`` and ``after`` (naive UTC).
    CURRENT_TIMESTAMP keeps whole seconds, so ``before`` is rounded down."""
    at = stamp(value)
    assert before.replace(microsecond=0) <= at <= after, (before, at, after)


# ── Writing (seeding only; the code under test never goes through these) ──


def add_prospect_row(db_path: str, pid: str, **values: Any) -> str:
    """A prospect written straight to the table, with an old updated_at so a
    write that bumps it shows."""
    row = {
        "id": pid,
        "first_name": "Pat",
        "last_name": "Example",
        "email": f"{pid}@example.com",
        "status": "new",
        "created_at": LONG_AGO,
        "updated_at": LONG_AGO,
    }
    row.update(values)
    insert(db_path, "prospects", **row)
    return pid


def add_company_row(db_path: str, cid: str, **values: Any) -> str:
    row = {
        "id": cid,
        "name": f"Company {cid}",
        "domain": f"{cid}.example",
        "created_at": LONG_AGO,
        "updated_at": LONG_AGO,
    }
    row.update(values)
    insert(db_path, "companies", **row)
    return cid


def add_outbox_row(db_path: str, oid: str, prospect_id: str, **values: Any) -> str:
    row = {
        "id": oid,
        "campaign_id": "camp1",
        "prospect_id": prospect_id,
        "step": 1,
        "kind": "sequence",
        "to_email": f"{prospect_id}@example.com",
        "subject": "Hello",
        "body": "A short note.",
        "status": "pending_review",
        "send_at": "2026-12-14T09:00:00",
        "created_at": LONG_AGO,
        "updated_at": LONG_AGO,
    }
    row.update(values)
    insert(db_path, "outbox", **row)
    return oid
