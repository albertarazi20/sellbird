"""Plain SQL on a test's database file, so a test sees what was really stored
rather than what the code under test reports.

Every function takes the database as a path (``str`` or ``Path``). A caller
that holds a StateManager (or anything else with a ``db_path``) may pass that
instead: ``path_of`` is the one adapter, and every reader goes through it.

Seeding goes through ``execute`` too, so a test of one write never leans on
another write of the code under test.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from typing import Any, Literal, NamedTuple, Protocol, overload


class _HasDbPath(Protocol):
    db_path: Any


Database = str | os.PathLike[str] | _HasDbPath

# Left out of a whole-database snapshot. agent_requests logs every call made
# with the agent's key, refused or not, so it grows on calls that change
# nothing else. SQLite's own bookkeeping (sqlite_sequence, which counts
# agent_requests' AUTOINCREMENT ids) is never part of a snapshot.
SNAPSHOT_SKIP: tuple[str, ...] = ("agent_requests",)


def path_of(db: Database) -> str:
    """The database file: the path as given, or a StateManager's ``db_path``."""
    return os.fspath(getattr(db, "db_path", db))


# ── Reading ──


def rows(db: Database, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
    """Every row a query returns, as plain dicts."""
    with contextlib.closing(sqlite3.connect(path_of(db))) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


@overload
def one(
    db: Database, sql: str, params: tuple | list = (), *, missing_ok: Literal[False] = False
) -> dict[str, Any]: ...
@overload
def one(
    db: Database, sql: str, params: tuple | list = (), *, missing_ok: bool
) -> dict[str, Any] | None: ...
def one(
    db: Database, sql: str, params: tuple | list = (), *, missing_ok: bool = False
) -> dict[str, Any] | None:
    """The single row a query returns. More than one row is always a failure;
    no row is a failure too, unless the caller passes ``missing_ok=True``, in
    which case it is None."""
    found = rows(db, sql, params)
    assert len(found) <= 1, f"expected one row, got {len(found)}: {sql}"
    if not found:
        assert missing_ok, f"expected one row, got none: {sql}"
        return None
    return found[0]


def scalar(db: Database, sql: str, params: tuple | list = ()) -> Any:
    """The first column of the first row, or None when there is no row."""
    with contextlib.closing(sqlite3.connect(path_of(db))) as conn:
        found = conn.execute(sql, tuple(params)).fetchone()
    return found[0] if found else None


def table(db: Database, name: str) -> list[dict[str, Any]]:
    """A whole table, in the order its rows were written."""
    return rows(db, f'SELECT * FROM "{name}" ORDER BY rowid')


def count(db: Database, name: str, where: str = "1", params: tuple | list = ()) -> int:
    return scalar(db, f'SELECT COUNT(*) FROM "{name}" WHERE {where}', params)


def tables(db: Database) -> list[str]:
    """Every table the schema holds, SQLite's own bookkeeping left out."""
    return [
        r["name"]
        for r in rows(
            db,
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name",
        )
    ]


def snapshot(
    db: Database, *names: str, skip: tuple[str, ...] = SNAPSHOT_SKIP
) -> dict[str, list[dict[str, Any]]]:
    """Tables as they stand, to compare before and after a call. With no
    names, every table but those in ``skip`` (see SNAPSHOT_SKIP)."""
    chosen = names or tuple(t for t in tables(db) if t not in skip)
    return {name: table(db, name) for name in chosen}


def setting(db: Database, key: str) -> str | None:
    """A stored setting's value, or None when the key was never written."""
    row = one(db, "SELECT value FROM settings WHERE key = ?", (key,), missing_ok=True)
    return None if row is None else row["value"]


class Action(NamedTuple):
    """One row of the actions log. Compares equal to a plain
    (action_type, agent, details) tuple."""

    action_type: str
    agent: str
    details: dict[str, Any]


def actions(db: Database, action_type: str | None = None) -> list[Action]:
    """The actions log, oldest first, every type or only ``action_type``."""
    where, params = ("WHERE action_type = ?", (action_type,)) if action_type else ("", ())
    return [
        Action(r["action_type"], r["agent"], json.loads(r["details_json"] or "{}"))
        for r in rows(db, f"SELECT * FROM actions {where} ORDER BY created_at, rowid", params)
    ]


# ── Writing (seeding only; the code under test never goes through these) ──


def execute(db: Database, sql: str, params: tuple | list = ()) -> None:
    with contextlib.closing(sqlite3.connect(path_of(db))) as conn:
        conn.execute(sql, tuple(params))
        conn.commit()


def execute_script(db: Database, script: str) -> None:
    with contextlib.closing(sqlite3.connect(path_of(db))) as conn:
        conn.executescript(script)
        conn.commit()


def insert(db: Database, table_name: str, /, **values: Any) -> None:
    """One row, column=value. Positional-only so a column may be called "name"."""
    cols = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    execute(db, f'INSERT INTO "{table_name}" ({cols}) VALUES ({marks})', tuple(values.values()))
