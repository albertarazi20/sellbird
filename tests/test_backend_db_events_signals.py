"""Database layer: events and their deliveries, the agent's request log, the
signal vocabulary and its trigger, observations, runs, cohorts.

Each test calls one write and reads the rows back with plain sqlite3.
Data is invented (example.com, .example).
"""

import sqlite3

import pytest

import sellbird.state
from tests.helpers.backend_db import (
    FROZEN_ISO,
    add_prospect_row,
    assert_stamped_between,
    freeze_clock,
    utcnow,
)
from tests.helpers.db import count, execute, insert, one, rows, table

pytestmark = pytest.mark.asyncio


async def _vocabulary(state, **codes: str) -> None:
    """Signal codes with the given status, written through the method under test
    elsewhere in this file."""
    for code, status in codes.items():
        await state.upsert_signal_code(code, label=code.title(), status=status)


# ── Events ──


async def test_record_event_writes_one_row(state, monkeypatch):
    freeze_clock(monkeypatch)

    event_id = await state.record_event("reply.received", {"person": {"id": "p1"}, "n": 2})

    assert table(state.db_path, "events") == [
        {
            "id": event_id,
            "type": "reply.received",
            "payload_json": '{"person": {"id": "p1"}, "n": 2}',
            "created_at": FROZEN_ISO,
        }
    ]


async def test_record_delivery_inserts_then_updates_the_same_row(state, monkeypatch):
    freeze_clock(monkeypatch)
    endpoint = "https://hooks.example/sellbird"

    await state.record_delivery(
        "evt_1",
        endpoint,
        status="retrying",
        attempts=1,
        response_status=503,
        error="e" * 300,
        next_attempt_at="2026-12-13T10:00:00",
    )
    await state.record_delivery(
        "evt_1", "https://other.example/hook", status="delivered", attempts=1, response_status=200
    )
    await state.record_delivery(
        "evt_1", endpoint, status="delivered", attempts=2, response_status=200
    )

    assert table(state.db_path, "event_deliveries") == [
        {
            "event_id": "evt_1",
            "endpoint": endpoint,
            "status": "delivered",
            "attempts": 2,
            "response_status": 200,
            "error": "",
            "next_attempt_at": None,
            "updated_at": FROZEN_ISO,
        },
        {
            "event_id": "evt_1",
            "endpoint": "https://other.example/hook",
            "status": "delivered",
            "attempts": 1,
            "response_status": 200,
            "error": "",
            "next_attempt_at": None,
            "updated_at": FROZEN_ISO,
        },
    ]


async def test_record_delivery_keeps_only_the_start_of_a_long_error(state):
    await state.record_delivery(
        "evt_1", "https://hooks.example/a", status="retrying", attempts=1, error="e" * 300
    )

    assert one(state.db_path, "SELECT error FROM event_deliveries") == {"error": "e" * 200}


async def test_get_events_reads_nothing_and_survives_a_corrupt_payload(state):
    assert await state.get_events() == []

    insert(
        state.db_path,
        "events",
        id="evt_bad",
        type="lead.created",
        payload_json="{bad",
        created_at="2026-12-13T09:00:00",
    )
    insert(state.db_path, "event_deliveries", event_id="evt_bad", endpoint="https://hooks.example")

    (event,) = await state.get_events()
    assert event["data"] == {}
    assert [d["endpoint"] for d in event["deliveries"]] == ["https://hooks.example"]


async def test_person_for_event_for_nobody_is_just_the_id(state):
    add_prospect_row(state.db_path, "p1", stage="", lead_source="")

    assert await state.person_for_event("missing") == {"id": "missing"}
    person = await state.person_for_event("p1")
    assert (person["stage"], person["source"]) == ("new", "cold_email")


# ── The agent's request log ──


async def test_log_agent_request_truncates_and_keeps_only_the_newest(state, monkeypatch):
    monkeypatch.setattr(sellbird.state, "AGENT_LOG_KEEP", 3)

    before = utcnow()
    await state.log_agent_request("DELETEALL", "/api/" + "x" * 300, 200)
    first = one(state.db_path, "SELECT * FROM agent_requests")
    assert_stamped_between(first.pop("created_at"), before, utcnow())
    assert first == {
        "id": 1,
        "method": "DELETEAL",
        "path": ("/api/" + "x" * 300)[:200],
        "status": 200,
    }

    for n in range(2, 7):
        await state.log_agent_request("GET", f"/api/{n}", 200 + n)

    assert rows(state.db_path, "SELECT id, path FROM agent_requests ORDER BY id") == [
        {"id": 4, "path": "/api/4"},
        {"id": 5, "path": "/api/5"},
        {"id": 6, "path": "/api/6"},
    ]


# ── Signal vocabulary ──


async def test_upsert_signal_code_writes_every_column(state):
    before = utcnow()
    await state.upsert_signal_code(
        "RUNS_ADS",
        label="Runs ads",
        description="Has an ads pixel",
        category="marketing",
        value_type="bool",
        collector="profile",
        cost_note="free",
        confidence_floor=0.5,
    )

    row = one(state.db_path, "SELECT * FROM signal_codes")
    assert_stamped_between(row.pop("created_at"), before, utcnow())
    assert_stamped_between(row.pop("updated_at"), before, utcnow())
    assert row == {
        "code": "RUNS_ADS",
        "label": "Runs ads",
        "description": "Has an ads pixel",
        "category": "marketing",
        "value_type": "bool",
        "collector": "profile",
        "cost_note": "free",
        "status": "proposed",
        "confidence_floor": 0.5,
    }


async def test_upsert_signal_code_never_undoes_the_users_decision(state):
    await state.upsert_signal_code("RUNS_ADS", label="Old")
    execute(state.db_path, "UPDATE signal_codes SET status = 'rejected'")

    # Re-seeding the catalog refreshes the text and keeps the decision.
    await state.upsert_signal_code("RUNS_ADS", label="New", cost_note="free")
    assert one(state.db_path, "SELECT label, cost_note, status FROM signal_codes") == {
        "label": "New",
        "cost_note": "free",
        "status": "rejected",
    }

    # An explicit status is a decision of its own.
    await state.upsert_signal_code("RUNS_ADS", label="New", status="confirmed")
    assert one(state.db_path, "SELECT status FROM signal_codes") == {"status": "confirmed"}


async def test_set_signal_status_writes_only_that_code(state):
    await _vocabulary(state, RUNS_ADS="proposed", HAS_BOOKING="proposed")
    other = one(state.db_path, "SELECT * FROM signal_codes WHERE code = 'HAS_BOOKING'")

    assert await state.set_signal_status("RUNS_ADS", "confirmed") is True
    assert await state.set_signal_status("NOT_A_CODE", "confirmed") is False

    assert one(state.db_path, "SELECT status FROM signal_codes WHERE code = 'RUNS_ADS'") == {
        "status": "confirmed"
    }
    assert one(state.db_path, "SELECT * FROM signal_codes WHERE code = 'HAS_BOOKING'") == other
    assert count(state.db_path, "signal_codes") == 2


async def test_set_signal_status_refuses_an_unknown_status_and_writes_nothing(state):
    await _vocabulary(state, RUNS_ADS="proposed")
    before = table(state.db_path, "signal_codes")

    with pytest.raises(ValueError):
        await state.set_signal_status("RUNS_ADS", "enabled")

    assert table(state.db_path, "signal_codes") == before


async def test_confirmed_signal_codes_are_only_the_ones_a_human_confirmed(state):
    await _vocabulary(state, A_CODE="confirmed", B_CODE="proposed", C_CODE="rejected")

    assert await state.confirmed_signal_codes() == {"A_CODE"}


# ── Observations and the vocabulary trigger ──


async def test_add_observation_writes_every_column(state):
    await _vocabulary(state, RUNS_ADS="confirmed")

    obs_id = await state.add_observation(
        "RUNS_ADS",
        company_id="co1",
        prospect_id="p1",
        collector="profile",
        value_num=1,
        value_text="google",
        confidence=0.8,
        evidence_url="https://plumbing.example",
        run_id="run1",
        observed_at="2026-12-01T00:00:00",
    )

    assert table(state.db_path, "observations") == [
        {
            "id": obs_id,
            "company_id": "co1",
            "prospect_id": "p1",
            "signal_code": "RUNS_ADS",
            "collector": "profile",
            "value_num": 1.0,
            "value_text": "google",
            "confidence": 0.8,
            "evidence_url": "https://plumbing.example",
            "observed_at": "2026-12-01T00:00:00",
            "run_id": "run1",
        }
    ]


async def test_add_observation_without_a_time_is_stamped_now(state):
    await _vocabulary(state, RUNS_ADS="confirmed")

    before = utcnow()
    await state.add_observation("RUNS_ADS", company_id="co1")

    row = one(state.db_path, "SELECT value_num, observed_at FROM observations")
    assert row["value_num"] is None
    assert_stamped_between(row["observed_at"], before, utcnow())


async def test_the_trigger_refuses_a_code_outside_the_vocabulary(state):
    await _vocabulary(state, RUNS_ADS="confirmed")

    with pytest.raises(sqlite3.IntegrityError, match="unknown signal_code"):
        await state.add_observation("RUNS_ADDS", company_id="co1")

    assert count(state.db_path, "observations") == 0


async def test_add_observations_is_all_or_nothing(state):
    await _vocabulary(state, RUNS_ADS="confirmed")

    with pytest.raises(sqlite3.IntegrityError):
        await state.add_observations(
            [
                {"signal_code": "RUNS_ADS", "company_id": "co1"},
                {"signal_code": "TYPO", "company_id": "co2"},
            ]
        )

    assert count(state.db_path, "observations") == 0


async def test_add_observations_writes_each_row_with_the_batch_run(state):
    await _vocabulary(state, RUNS_ADS="confirmed", HAS_BOOKING="confirmed")

    assert await state.add_observations([]) == 0
    written = await state.add_observations(
        [
            {"signal_code": "RUNS_ADS", "company_id": "co1", "value_num": 0},
            {
                "signal_code": "HAS_BOOKING",
                "company_id": "co1",
                "value_num": 1,
                "run_id": "own-run",
                "confidence": "0.5",
            },
        ],
        run_id="batch-run",
    )

    assert written == 2
    got = rows(
        state.db_path,
        "SELECT signal_code, company_id, value_num, confidence, run_id FROM observations "
        "ORDER BY rowid",
    )
    assert got == [
        {
            "signal_code": "RUNS_ADS",
            "company_id": "co1",
            "value_num": 0.0,
            "confidence": 1.0,
            "run_id": "batch-run",
        },
        {
            "signal_code": "HAS_BOOKING",
            "company_id": "co1",
            "value_num": 1.0,
            "confidence": 0.5,
            "run_id": "own-run",
        },
    ]


async def test_yc_and_accelerator_readings(state):
    await _vocabulary(state, YC_BACKED="confirmed", ACCELERATOR="confirmed")
    await state.add_observation(
        "YC_BACKED",
        company_id="co1",
        collector="discover",
        value_num=1,
        observed_at="2026-12-01T00:00:00",
    )
    await state.add_observation(
        "YC_BACKED",
        company_id="co2",
        collector="profile",
        value_num=1,
        value_text="W25",
        observed_at="2026-12-01T00:00:00",
    )
    await state.add_observation("ACCELERATOR", company_id="co3", value_num=0)

    assert await state.yc_search_hit("co1") is True
    assert await state.yc_search_hit("co2") is False
    assert await state.yc_batch("co2") == "W25"
    assert await state.yc_batch("") is None
    assert await state.accelerator("") is None
    assert await state.accelerator("co3") is None


async def test_cohort_with_nothing_required_is_empty(state):
    await _vocabulary(state, RUNS_ADS="confirmed")
    await state.add_observation("RUNS_ADS", company_id="co1", value_num=1)

    assert await state.cohort([]) == []
    assert await state.cohort_companies([], []) == (0, [])
    assert await state.cohort(["RUNS_ADS"]) == ["co1"]


# ── Runs ──


async def test_start_and_finish_run_write_the_row(state):
    before = utcnow()
    run_id = await state.start_run("discover", provider="osm", params={"city": "Springfield"})

    row = one(state.db_path, "SELECT * FROM runs")
    assert_stamped_between(row.pop("started_at"), before, utcnow())
    assert row == {
        "id": run_id,
        "stage": "discover",
        "status": "running",
        "provider": "osm",
        "records": 0,
        "cost_usd": 0.0,
        "params_json": '{"city": "Springfield"}',
        "error": "",
        "ended_at": None,
    }

    await state.finish_run(run_id, status="failed", records=12, cost_usd=0.25, error="e" * 600)

    row = one(state.db_path, "SELECT status, records, cost_usd, error, ended_at FROM runs")
    assert_stamped_between(row.pop("ended_at"), before, utcnow())
    assert row == {"status": "failed", "records": 12, "cost_usd": 0.25, "error": "e" * 500}


async def test_sweep_stale_runs_closes_only_old_running_ones(state):
    insert(state.db_path, "runs", id="old", status="running")
    execute(state.db_path, "UPDATE runs SET started_at = datetime('now', '-7 hours')")
    insert(state.db_path, "runs", id="fresh", status="running")
    insert(state.db_path, "runs", id="done", status="completed")
    execute(
        state.db_path, "UPDATE runs SET started_at = datetime('now', '-9 hours') WHERE id = 'done'"
    )
    untouched = table(state.db_path, "runs")[1:]

    before = utcnow()
    assert await state.sweep_stale_runs(older_than_hours=6) == 1

    old = one(state.db_path, "SELECT status, ended_at FROM runs WHERE id = 'old'")
    assert old["status"] == "stale"
    assert_stamped_between(old["ended_at"], before, utcnow())
    assert table(state.db_path, "runs")[1:] == untouched
