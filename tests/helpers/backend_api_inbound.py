"""Shared set-up for tests/test_backend_api_inbound*.py: the dashboard's
inbound, agent-access and inbox routes, each checked against the database it
writes.

``isolate`` points everything the dashboard reads or writes besides the
database (which the ``client`` fixture already moves) into a test's tmp_path:
the config file, .env, the pid and log files, and fresh in-memory pane
sessions, card passes and "go to" bus. Every name, address and number here is
made up (example.com / .test addresses, 555-01xx numbers)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

import sellbird.config
import sellbird.dashboard as dash
from sellbird import dashboard_auth as auth
from sellbird.paths import PROJECT_ROOT
from sellbird.state import StateManager
from tests.helpers.db import insert, rows

ORIGIN = "http://127.0.0.1:5555"
# A made-up person, in the 555-01xx range that is never a real line.
PERSON = "p1"
PHONE = "+13035550142"
PHONE_AS_TYPED = "(303) 555-0142"


def run(coro):
    return asyncio.run(coro)


# ── The database, read and written directly (tests/helpers/db.py) ──


def agent_calls(db) -> list[tuple[str, str, int]]:
    """(method, path, status) of every call made with the agent's key, oldest first."""
    return [
        (r["method"], r["path"], r["status"])
        for r in rows(db, "SELECT method, path, status FROM agent_requests ORDER BY id")
    ]


def state_of(db) -> StateManager:
    return StateManager(str(db))


def add_person(
    db,
    pid: str = PERSON,
    *,
    first_name: str = "Pat",
    last_name: str = "Example",
    email: str = "pat@example.com",
    phone: str = PHONE_AS_TYPED,
    status: str = "contacted",
    timezone: str = "",
) -> str:
    insert(
        db,
        "prospects",
        id=pid,
        first_name=first_name,
        last_name=last_name,
        email=email,
        email_status="verified",
        phone=phone,
        status=status,
        timezone=timezone,
        company="Example Roofing",
    )
    return pid


def add_yes(db, phone: str = PHONE, channel: str = "sms", prospect_id: str = PERSON) -> str:
    """A stored yes, recorded the way the dashboard records one."""
    return run(
        state_of(db).add_consent(
            phone=phone,
            channel=channel,
            status="granted",
            prospect_id=prospect_id,
            source="form",
            evidence="Ticked the texts box on the quote form",
        )
    )


# ── Everything else the dashboard touches ──


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def use_config(monkeypatch, folder, **sections) -> Path:
    """The config file every route reads: a copy of the shipped sellbird.yaml
    in ``folder`` with ``sections`` laid over it (nested dicts merge), for
    example ``texting={"enabled": True}``. Call again to change it."""
    base = yaml.safe_load((PROJECT_ROOT / "sellbird.yaml").read_text(encoding="utf-8"))
    path = Path(folder) / "sellbird.yaml"
    path.write_text(yaml.safe_dump(_merge(base, sections)), encoding="utf-8")
    monkeypatch.setattr(sellbird.config, "_find_config_file", lambda: str(path))
    return path


def fresh_panes(monkeypatch) -> auth.PaneSessions:
    """New pane sessions, seen by both the routes and the guard."""
    panes = auth.PaneSessions()
    monkeypatch.setattr(dash, "pane_sessions", panes)
    for mw in dash.app.user_middleware:
        if mw.cls is auth.DashboardGuard:
            monkeypatch.setitem(mw.kwargs, "panes", panes)
    # Rebuilt on the next request around the new sessions; put back afterwards.
    monkeypatch.setattr(dash.app, "middleware_stack", None)
    return panes


def isolate(monkeypatch, folder) -> Path:
    """Config, .env, pid and log files in ``folder``; fresh panes, card passes
    and page bus. Returns the config file's path."""
    folder = Path(folder)
    monkeypatch.setattr(dash, "ENV_FILE", folder / ".env")
    monkeypatch.setattr(dash, "PID_FILE", folder / "sellbird.pid")
    monkeypatch.setattr(dash, "LOG_FILE", folder / "sellbird.log")
    monkeypatch.setattr(dash, "_nav", dash._NavBus())
    monkeypatch.setattr(dash, "_card_passes", dash._CardPasses())
    fresh_panes(monkeypatch)
    return use_config(monkeypatch, folder)


def browser() -> TestClient:
    """A browser on the dashboard's own origin with no token."""
    return TestClient(dash.app, base_url=ORIGIN)


def pane_headers(agent_client) -> dict:
    """Sign a browser pane in with a code the agent made; its Authorization header."""
    code = agent_client.post("/api/pane/code").json()["code"]
    with browser() as http:
        token = http.post(auth.PANE_PATH, json={"code": code}).json()["token"]
    return {"Authorization": f"Bearer {token}"}
