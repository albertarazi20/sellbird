"""Database layer: the company register and the prospect export, read from a
real database (not a stand-in query function).

The do-not-contact list is always handed in or monkeypatched: these tests
never read the checkout's own config file. Data is invented (.example).
"""

from types import SimpleNamespace

import pytest

import sellbird.config
import sellbird.register as register
from sellbird.config import ComplianceConfig, ConfigError, ConfigFileNotFoundError
from sellbird.export import collect_prospects
from sellbird.register import build_register, sqlite_query
from tests.helpers.backend_db import add_company_row, add_outbox_row, add_prospect_row
from tests.helpers.db import insert, snapshot

pytestmark = pytest.mark.asyncio


def _config(do_not_contact: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        icp=SimpleNamespace(industries=[], titles=[], hiring_signals=[]),
        compliance=ComplianceConfig(do_not_contact=do_not_contact),
        channels=SimpleNamespace(email=SimpleNamespace(send_to_risky=False)),
    )


def _seed_register(db_path: str) -> None:
    add_company_row(db_path, "queued", domain="queued.example")
    add_prospect_row(
        db_path,
        "p1",
        company_id="queued",
        email="pat@queued.example",
        status="queued",
        email_status="verified",
    )

    add_company_row(db_path, "stopped", domain="stopped.example")
    add_prospect_row(
        db_path,
        "p2",
        company_id="stopped",
        email="sam@stopped.example",
        status="lost",
        email_status="verified",
    )
    add_outbox_row(db_path, "o2", "p2", status="rejected", to_email="sam@stopped.example")

    add_company_row(
        db_path, "profiled", domain="profiled.example", profile_checked_at="2026-12-01 10:00:00"
    )
    insert(db_path, "signal_codes", code="CONTACT_FORM_URL")
    insert(
        db_path,
        "observations",
        id="obs1",
        company_id="profiled",
        signal_code="CONTACT_FORM_URL",
        value_text="https://profiled.example/contact",
    )

    add_company_row(db_path, "blocked", domain="blocked.example")


async def test_register_says_why_each_company_was_not_contacted(state):
    _seed_register(state.db_path)
    before = snapshot(state.db_path)

    found = {r["id"]: r for r in await build_register(sqlite_query(state.db_path), _config([]))}

    assert {cid: (r["status"], r["why_not_contacted"]) for cid, r in found.items()} == {
        "queued": ("Queued", "Staged for a campaign"),
        "stopped": ("Not contacted", "Drafts were rejected or blocked before sending"),
        "profiled": (
            "Not processed yet",
            "Website read; Sellbird hasn't looked for contacts here yet. Contact form available.",
        ),
        "blocked": ("Not processed yet", "Found by search; website not read yet"),
    }
    assert found["profiled"]["contact_form"] == "https://profiled.example/contact"
    assert found["queued"]["contacts"] == "Pat Example: pat@queued.example [verified]"
    # Reading the register writes nothing.
    assert snapshot(state.db_path) == before


async def test_register_for_one_company_reads_only_that_company(state):
    _seed_register(state.db_path)

    rows = await build_register(sqlite_query(state.db_path), _config([]), company_id="stopped")

    assert [(r["id"], r["contacts"]) for r in rows] == [
        ("stopped", "Pat Example: sam@stopped.example [verified] [not relevant]")
    ]


async def test_register_falls_back_to_the_loaded_list_when_the_file_cannot_be_read(
    state, monkeypatch
):
    _seed_register(state.db_path)

    def unreadable(config):
        raise OSError("config file is locked")

    monkeypatch.setattr(register, "live_do_not_contact", unreadable)

    found = {
        r["id"]: r
        for r in await build_register(sqlite_query(state.db_path), _config(["blocked.example"]))
    }

    assert (found["blocked"]["status"], found["blocked"]["why_not_contacted"]) == (
        "Excluded",
        "On your do-not-contact list",
    )
    assert found["queued"]["status"] == "Queued"


# ── Export without a loaded config reads the list from the file ──


def _seed_export(db_path: str) -> None:
    add_prospect_row(db_path, "p1", email="pat@open.example", email_status="verified", score=9)
    add_prospect_row(db_path, "p2", email="sam@blocked.example", email_status="verified", score=5)
    add_prospect_row(db_path, "p3", email="lee@open.example", email_status="guess", score=7)
    add_prospect_row(
        db_path, "p4", email="kim@open.example", email_status="risky", status="opted_out"
    )


async def test_export_without_config_leaves_out_the_files_do_not_contact_list(state, monkeypatch):
    _seed_export(state.db_path)
    monkeypatch.setattr(sellbird.config, "do_not_contact_from_file", lambda: ["blocked.example"])

    rows = await collect_prospects(state)

    assert [r["email"] for r in rows] == ["pat@open.example"]
    assert rows[0]["score"] == 9 and rows[0]["email_status"] == "verified"


async def test_export_without_a_config_file_has_no_list(state, monkeypatch):
    _seed_export(state.db_path)

    def missing():
        raise ConfigFileNotFoundError("no sellbird.yaml")

    monkeypatch.setattr(sellbird.config, "do_not_contact_from_file", missing)

    rows = await collect_prospects(state)

    assert [r["email"] for r in rows] == ["pat@open.example", "sam@blocked.example"]


async def test_export_refuses_when_the_list_cannot_be_read(state, monkeypatch):
    _seed_export(state.db_path)

    def broken():
        raise ValueError("do_not_contact: 'not a domain' is not an address or domain")

    monkeypatch.setattr(sellbird.config, "do_not_contact_from_file", broken)

    with pytest.raises(ConfigError, match="Fix it before exporting"):
        await collect_prospects(state)
    # A full dump has no outreach filter, so it never needs the list.
    assert len(await collect_prospects(state, include_all=True)) == 4
