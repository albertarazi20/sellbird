"""Shared by tests/test_backend_api_outbound*.py: seed rows (the database is
read back with tests/helpers/db.py), point the dashboard at a config file in
tmp_path, and keep .env writes out of the test process's own environment.

Every name, address and business here is invented (example.com and .test)."""

import asyncio
import json
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

import sellbird.config as config_mod
import sellbird.dashboard as dash
from sellbird.paths import PROJECT_ROOT
from tests.helpers.db import execute, insert

ORIGIN = "http://127.0.0.1:5555"

# ── Seeding ──


def add_person(db, pid: str, email: str, status: str = "new", **cols) -> str:
    values = {
        "id": pid,
        "email": email,
        "status": status,
        "first_name": "Pat",
        "last_name": "Example",
        "company": "Example Roofing",
        "email_status": "verified",
        **cols,
    }
    insert(db, "prospects", **values)
    return pid


def add_outbox(
    db,
    oid: str,
    pid: str,
    status: str = "pending_review",
    *,
    step: int = 1,
    kind: str = "sequence",
    error: str = "",
    approved_by: str = "",
    campaign_id: str = "",
    to_email: str = "pat@example.com",
) -> str:
    execute(
        db,
        "INSERT INTO outbox (id, campaign_id, prospect_id, kind, step, to_email, subject, body, "
        "status, send_at, error, approved_by) VALUES (?, ?, ?, ?, ?, ?, 'A quick one', "
        "'Hi Pat, a short note.', ?, '2026-10-20T09:00:00', ?, ?)",
        (oid, campaign_id, pid, kind, step, to_email, status, error, approved_by),
    )
    return oid


def add_campaign(db, cid: str, prospect_ids: list[str], created_at: str, name: str = "") -> str:
    execute(
        db,
        "INSERT INTO campaigns (id, name, channel, sequence_json, prospect_ids_json, status, "
        "created_at) VALUES (?, ?, 'email', '[]', ?, 'active', ?)",
        (cid, name or cid, json.dumps(prospect_ids), created_at),
    )
    return cid


# ── The config file the dashboard reads and writes ──


def template_copy(folder: Path, name: str = "sellbird.yaml") -> Path:
    """The tracked sellbird.yaml template, copied byte for byte into folder."""
    path = folder / name
    shutil.copy(PROJECT_ROOT / "sellbird.yaml", path)
    return path


def trained_config(folder: Path, name: str = "sellbird.yaml", **sections) -> Path:
    """The template with an invented business filled in, plus any section
    overrides (merged one level deep)."""
    data = yaml.safe_load((PROJECT_ROOT / "sellbird.yaml").read_text(encoding="utf-8"))
    data["persona"].update(
        {"name": "Pat Example", "company": "Example Roofing Co", "email": "pat@example.com"}
    )
    data["product"].update(
        {"name": "Roof Check", "description": "Roof inspections for homeowners."}
    )
    data["icp"].update(
        {
            "industries": ["roofing contractor", "gutter installer"],
            "geography": ["Springfield"],
            "titles": ["Owner"],
        }
    )
    for key, value in sections.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key].update(value)
        else:
            data[key] = value
    path = folder / name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def point_config_at(monkeypatch, path: Path) -> Path:
    """Sellbird looks for its config next to ``path`` only, with the same rule
    as a checkout: a sellbird.local.yaml beside it wins once it exists."""

    def find() -> str:
        local = path.with_name("sellbird.local.yaml")
        return str(local if local.exists() else path)

    monkeypatch.setattr(config_mod, "_find_config_file", find)
    return path


def read_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


# ── .env writes ──


def keep_environ(monkeypatch, *keys: str) -> None:
    """A route that writes .env also loads it into os.environ; make sure each
    key is put back as it was (absent included) when the test ends."""
    for key in keys:
        monkeypatch.setenv(key, os.environ.get(key, ""))
        monkeypatch.delenv(key)


# ── Clients ──


@contextmanager
def agent_client(folder: Path) -> Iterator[TestClient]:
    """The dashboard called with the agent's token (kept in ``folder``)."""
    dash.agent_token_store.configure(folder / "agent-token")
    try:
        token = dash.agent_token_store.get()
        with TestClient(
            dash.app, base_url=ORIGIN, headers={"Authorization": f"Bearer {token}"}
        ) as c:
            yield c
    finally:
        dash.agent_token_store.configure(dash.AGENT_TOKEN_FILE)


async def _finished(task) -> None:
    await asyncio.wait({task})


def settle_discovery(client: TestClient) -> None:
    """Wait, on the dashboard's own loop, for the background run the last
    call started. No sleeping: the run's task is awaited directly."""
    task = dash._discovery_task
    if task is not None:
        client.portal.call(_finished, task)


def crash_tolerant(token: str) -> TestClient:
    """A dashboard client that answers a server error with a 500 instead of
    raising it in the test, for checking what a bad request gets back."""
    return TestClient(
        dash.app,
        base_url=ORIGIN,
        headers={"Authorization": f"Bearer {token}"},
        raise_server_exceptions=False,
    )
