"""Finding businesses, feedback and the read-only outbound numbers, through the
dashboard API, checked against the database.

Discovery is the one stage that spends money: a run here never reaches a
provider. ``run_prospecting`` and ``run_profile_stage`` are replaced by
recorders, and the background task they run in is awaited on the dashboard's
own loop (no sleeping). Names and addresses are invented."""

import asyncio
import json
from types import SimpleNamespace

import pytest

import sellbird.dashboard as dash
import sellbird.pipeline as pipeline
from sellbird.pipeline import PipelineReport
from sellbird.state import StateManager
from tests.helpers.backend_api_outbound import (
    add_campaign,
    add_outbox,
    add_person,
    agent_client,
    point_config_at,
    settle_discovery,
    trained_config,
)
from tests.helpers.db import execute, rows, setting, snapshot

QUERIES = ["roofing contractor Springfield", "gutter installer Springfield"]


@pytest.fixture
def discovery(env, monkeypatch, tmp_path):
    """A trained config (two industries, one city) and recorders in place of
    the pipeline. ``calls`` holds what each run was asked to do; ``outcome``
    says what it does."""
    folder = tmp_path / "checkout"
    folder.mkdir()
    point_config_at(monkeypatch, trained_config(folder))
    monkeypatch.setattr(dash, "_discovery_task", None)
    monkeypatch.setattr(dash, "_discovery_report", None)
    monkeypatch.setattr(dash, "_discovery_kind", "discover")
    calls: list[dict] = []
    outcome: dict = {"error": None}

    async def run_prospecting(state, config, provider, queries, max_spend=1.0, **kwargs):
        calls.append(
            {
                "kind": "discover",
                "db": state.db_path,
                "provider": provider,
                "queries": [q.keyword() for q in queries],
                "max_spend": max_spend,
                "product": config.product.name,
            }
        )
        if outcome["error"]:
            raise outcome["error"]
        return PipelineReport(
            discover={"provider": provider, "companies_found": 3, "actual_cost": 0.002},
            profiled_companies=2,
            profile_observations=9,
            errors=["gutter installer Springfield: timed out"],
        )

    async def run_profile_stage(state, limit=100, stale_days=90, config=None):
        calls.append(
            {
                "kind": "profile",
                "db": state.db_path,
                "limit": limit,
                "product": config.product.name if config else None,
            }
        )
        if outcome["error"]:
            raise outcome["error"]
        return 2, 5, "run-1"

    monkeypatch.setattr(pipeline, "run_prospecting", run_prospecting)
    monkeypatch.setattr(pipeline, "run_profile_stage", run_profile_stage)
    return {"calls": calls, "outcome": outcome, "db": env["db"]}


def _paused(db, value="stopped from dashboard"):
    execute(db, "INSERT INTO settings (key, value) VALUES ('discovery_paused', ?)", (value,))


# ── POST /api/discover/estimate ──


def test_an_estimate_prices_the_searches_and_records_nothing(env_client, discovery):
    before = snapshot(discovery["db"])
    r = env_client.post("/api/discover/estimate", json={"provider": "serper"})
    assert r.status_code == 200
    assert r.json() == {
        "provider": "serper",
        "queries": QUERIES,
        "query_count": 2,
        "estimated_cost": 0.002,
        "free": False,
    }
    free = env_client.post("/api/discover/estimate", json={"provider": "osm"}).json()
    assert free["estimated_cost"] == 0 and free["free"] is True and free["query_count"] == 2
    assert snapshot(discovery["db"]) == before
    assert discovery["calls"] == [] and dash._discovery_task is None


def test_cities_given_replace_the_configured_ones(env_client, discovery):
    r = env_client.post(
        "/api/discover/estimate",
        json={"provider": "serper", "cities": ["Riverton", "  ", " Lakeside "]},
    ).json()
    assert r["queries"] == [
        "roofing contractor Riverton",
        "roofing contractor Lakeside",
        "gutter installer Riverton",
        "gutter installer Lakeside",
    ]
    assert r["estimated_cost"] == 0.004


@pytest.mark.parametrize(
    "body, error",
    [
        ({"provider": "nope"}, "unknown provider 'nope'"),
        ({}, "unknown provider ''"),
        ({"provider": "osm", "preset": "yc"}, "needs a search provider"),
        ({"provider": "serper", "preset": "unicorns"}, "Unknown preset 'unicorns'"),
    ],
)
def test_an_estimate_it_cannot_make_is_a_400(env_client, discovery, body, error):
    before = snapshot(discovery["db"])
    r = env_client.post("/api/discover/estimate", json=body)
    assert r.status_code == 400 and error in r.json()["error"]
    assert snapshot(discovery["db"]) == before


def test_the_agent_may_price_a_search_but_never_run_one(env_client, discovery, tmp_path):
    _paused(discovery["db"])
    with agent_client(tmp_path / "data") as agent:
        priced = agent.post("/api/discover/estimate", json={"provider": "serper"})
        assert priced.status_code == 200 and priced.json()["query_count"] == 2
        assert agent.post("/api/discover/run", json={"provider": "serper"}).status_code == 403
        assert agent.post("/api/profile/run").status_code == 403
        assert agent.post("/api/discover/stop").status_code == 403
    assert setting(discovery["db"], "discovery_provider") is None
    assert setting(discovery["db"], "discovery_paused") == "stopped from dashboard"
    assert discovery["calls"] == [] and dash._discovery_task is None


# ── POST /api/discover/run ──


def test_a_run_records_its_source_lifts_the_stop_and_reports(env_client, discovery):
    _paused(discovery["db"])
    r = env_client.post(
        "/api/discover/run", json={"provider": "serper", "max_spend": 2.5, "depth": 20}
    )
    settle_discovery(env_client)
    assert r.json() == {"success": True, "queries": 2}
    assert setting(discovery["db"], "discovery_provider") == "serper"
    assert setting(discovery["db"], "discovery_paused") == ""  # the kill switch is reset
    assert discovery["calls"] == [
        {
            "kind": "discover",
            "db": str(discovery["db"]),
            "provider": "serper",
            "queries": QUERIES,
            "max_spend": 2.5,
            "product": "Roof Check",
        }
    ]
    menu = env_client.get("/api/discover/providers").json()
    assert menu["selected"] == "serper" and menu["paused"] == ""
    assert menu["running"] is False and menu["running_kind"] == "discover"
    assert menu["last_report"] == {
        "provider": "serper",
        "companies_found": 3,
        "actual_cost": 0.002,
        "profiled_companies": 2,
        "profile_observations": 9,
        "errors": ["gutter installer Springfield: timed out"],
    }


@pytest.mark.parametrize(
    "body, cap",
    [
        ({"provider": "osm"}, 1.0),
        ({"provider": "osm", "max_spend": None}, 1.0),
        # 0 means spend nothing, not "use the default".
        ({"provider": "osm", "max_spend": 0}, 0.0),
        ({"provider": "osm", "max_spend": "2.5"}, 2.5),
    ],
)
def test_the_spend_cap_is_one_dollar_unless_one_is_given(env_client, discovery, body, cap):
    r = env_client.post("/api/discover/run", json=body)
    settle_discovery(env_client)
    assert r.json()["success"] is True
    assert [c["max_spend"] for c in discovery["calls"]] == [cap]


def test_a_run_that_fails_reports_why(env_client, discovery):
    discovery["outcome"]["error"] = RuntimeError("provider down")
    r = env_client.post("/api/discover/run", json={"provider": "osm"})
    settle_discovery(env_client)
    assert r.json()["success"] is True
    menu = env_client.get("/api/discover/providers").json()
    assert menu["last_report"] == {"errors": ["provider down"], "stopped": "failed"}
    assert menu["running"] is False


@pytest.mark.parametrize(
    "body, status",
    [
        ({"provider": "nope"}, 400),
        ({"provider": "osm", "preset": "funding"}, 400),
        ({"provider": "serper", "depth": "deep"}, 400),
    ],
)
def test_a_refused_run_records_nothing(env_client, discovery, body, status):
    _paused(discovery["db"])
    before = snapshot(discovery["db"])
    r = env_client.post("/api/discover/run", json=body)
    assert r.status_code == status and r.json()["success"] is False
    assert snapshot(discovery["db"]) == before  # the stop stays on, no source is chosen
    assert discovery["calls"] == [] and dash._discovery_task is None


@pytest.mark.parametrize("cap", ["nan", "Infinity", "lots", -1, True])
def test_a_spend_cap_that_is_not_a_number_starts_nothing(env_client, discovery, cap):
    """The cap is the only thing between a run and the provider bill: NaN and
    infinity compare as "under the cap" for ever."""
    r = env_client.post("/api/discover/run", json={"provider": "serper", "max_spend": cap})
    settle_discovery(env_client)
    assert r.json()["success"] is False
    assert discovery["calls"] == []
    assert setting(discovery["db"], "discovery_provider") is None


def test_nothing_starts_while_a_run_is_going(env_client, discovery, monkeypatch):
    _paused(discovery["db"])
    monkeypatch.setattr(dash, "_discovery_task", SimpleNamespace(done=lambda: False))
    before = snapshot(discovery["db"])
    for path in ("/api/discover/run", "/api/profile/run"):
        r = env_client.post(path, json={"provider": "osm"})
        assert r.status_code == 409
        assert r.json() == {"success": False, "message": "a run is already going"}
    assert snapshot(discovery["db"]) == before
    assert discovery["calls"] == []


# ── POST /api/discover/stop ──


def test_stop_sets_the_kill_switch_a_run_reads(env_client, discovery):
    assert env_client.post("/api/discover/stop").json() == {"success": True}
    assert setting(discovery["db"], "discovery_paused") == "stopped from dashboard"
    assert env_client.get("/api/discover/providers").json()["paused"] == "stopped from dashboard"


# ── POST /api/profile/run ──


def _companies(db):
    for cid, name, domain in (
        ("co1", "Example Roofing", "roofing.example.com"),
        ("co2", "Example Gutters", "gutters.example.com"),
        ("co3", "Example Vans", ""),  # no site to read
    ):
        execute(
            db, "INSERT INTO companies (id, name, domain) VALUES (?, ?, ?)", (cid, name, domain)
        )
    execute(
        db,
        "INSERT INTO companies (id, name, domain, profile_checked_at) "
        "VALUES ('co4', 'Example Fresh', 'fresh.example.com', CURRENT_TIMESTAMP)",
    )


def test_profiling_with_nothing_to_read_starts_nothing(env_client, discovery):
    execute(discovery["db"], "INSERT INTO companies (id, name, domain) VALUES ('co3', 'Vans', '')")
    assert env_client.post("/api/profile/run").json() == {"success": True, "pending": 0}
    assert dash._discovery_task is None and dash._discovery_kind == "discover"
    assert discovery["calls"] == []


def test_profiling_reads_what_was_never_read_and_reports(env_client, discovery):
    _companies(discovery["db"])
    r = env_client.post("/api/profile/run")
    settle_discovery(env_client)
    assert r.json() == {"success": True, "pending": 2}
    assert discovery["calls"] == [
        {"kind": "profile", "db": str(discovery["db"]), "limit": 200, "product": "Roof Check"}
    ]
    menu = env_client.get("/api/discover/providers").json()
    assert menu["running_kind"] == "profile" and menu["running"] is False
    assert menu["last_report"] == {"profiled_companies": 2, "profile_observations": 5}


def test_a_profile_run_that_fails_reports_why(env_client, discovery):
    _companies(discovery["db"])
    discovery["outcome"]["error"] = RuntimeError("site reader crashed")
    r = env_client.post("/api/profile/run")
    settle_discovery(env_client)
    assert r.json()["success"] is True
    assert env_client.get("/api/discover/providers").json()["last_report"] == {
        "errors": ["site reader crashed"],
        "stopped": "failed",
    }


# ── GET /api/companies/{id}/contacts ──


def test_a_companys_contacts_are_its_own_best_first(env, env_client, tmp_path):
    db = env["db"]
    add_person(db, "p1", "pat@roofing.example.com", company_id="co1", score=40)
    add_person(db, "p2", "sam@roofing.example.com", company_id="co1", score=90)
    add_person(db, "p3", "lee@gutters.example.com", company_id="co2", score=99)
    with agent_client(tmp_path / "data") as agent:
        got = agent.get("/api/companies/co1/contacts")
    assert got.status_code == 200
    assert [(p["id"], p["score"], p["email"]) for p in got.json()] == [
        ("p2", 90, "sam@roofing.example.com"),
        ("p1", 40, "pat@roofing.example.com"),
    ]
    assert env_client.get("/api/companies/nobody/contacts").json() == []


# ── POST /api/feedback, GET /api/feedback/{type}/{id} ──


def test_feedback_is_stored_trimmed_and_read_back(env, env_client):
    r = env_client.post(
        "/api/feedback",
        json={"entity_type": "campaign", "entity_id": "c1", "comment": "  Shorter subjects.  "},
    ).json()
    assert r["success"] is True and len(r["id"]) == 12 and int(r["id"], 16) >= 0
    [row] = rows(env["db"], "SELECT * FROM feedback")
    assert (row["id"], row["entity_type"], row["entity_id"], row["comment"]) == (
        r["id"],
        "campaign",
        "c1",
        "Shorter subjects.",
    )
    assert row["created_at"]
    got = env_client.get("/api/feedback/campaign/c1").json()
    assert [f["comment"] for f in got] == ["Shorter subjects."]
    assert env_client.get("/api/feedback/contact/c1").json() == []


def test_feedback_fields_are_cut_to_size(env, env_client):
    r = env_client.post(
        "/api/feedback",
        json={"entity_type": "t" * 80, "entity_id": "i" * 150, "comment": "c" * 5000},
    ).json()
    assert r["success"] is True
    [row] = rows(env["db"], "SELECT entity_type, entity_id, comment FROM feedback")
    assert row == {"entity_type": "t" * 50, "entity_id": "i" * 100, "comment": "c" * 4000}


@pytest.mark.parametrize(
    "body",
    [
        {"entity_type": "campaign", "entity_id": "c1"},
        {"entity_type": "campaign", "entity_id": "c1", "comment": "   \n "},
        {"entity_type": "campaign", "entity_id": "c1", "comment": None},
        ["not", "an", "object"],
    ],
)
def test_feedback_without_a_comment_stores_nothing(env, env_client, body):
    r = env_client.post("/api/feedback", json=body)
    assert r.json() == {"success": False, "message": "Comment is required."}
    assert rows(env["db"], "SELECT * FROM feedback") == []


def test_feedback_reads_newest_first_and_only_for_that_entity(env, env_client):
    for fid, entity, comment, at in (
        ("f1", "c1", "First note", "2026-10-01 09:00:00"),
        ("f2", "c1", "Latest note", "2026-10-03 09:00:00"),
        ("f3", "c2", "Other campaign", "2026-10-04 09:00:00"),
        ("f4", "c1", "Middle note", "2026-10-02 09:00:00"),
    ):
        execute(
            env["db"],
            "INSERT INTO feedback (id, entity_type, entity_id, comment, created_at) "
            "VALUES (?, 'campaign', ?, ?, ?)",
            (fid, entity, comment, at),
        )
    got = env_client.get("/api/feedback/campaign/c1").json()
    assert [f["id"] for f in got] == ["f2", "f4", "f1"]


def test_feedback_given_before_sellbird_ever_ran_is_kept(client, monkeypatch, tmp_path):
    db = tmp_path / "fresh" / "data" / "sellbird.db"
    monkeypatch.setattr(dash, "DB_PATH", db)
    r = client.post(
        "/api/feedback",
        json={"entity_type": "campaign", "entity_id": "c1", "comment": "Mention the warranty."},
    )
    assert r.json()["success"] is True and db.exists()
    state = StateManager(str(db))
    asyncio.run(state.init_db())  # the first real start sets the rest of the database up
    notes = asyncio.run(state.get_writing_feedback())
    assert [n["comment"] for n in notes] == ["Mention the warranty."]
    assert [f["comment"] for f in client.get("/api/feedback/campaign/c1").json()] == [
        "Mention the warranty."
    ]


# ── GET /api/offers/accepted ──


def test_who_said_yes_newest_first_with_what_the_handoff_answered(env, env_client, tmp_path):
    db = env["db"]
    add_person(db, "p1", "pat@roofing.example.com", status="accepted_offer", first_name="Pat")
    add_person(db, "p2", "sam@gutters.example.com", status="accepted_offer", first_name="Sam")
    add_person(db, "p3", "lee@vans.example.com", status="interested", first_name="Lee")
    for cid, pid, intent, at in (
        ("c1", "p1", "accepted_offer", "2026-10-01T09:00:00"),
        ("c2", "p2", "accepted_offer", "2026-10-05T09:00:00"),
        ("c3", "p3", "interested", "2026-10-06T09:00:00"),
        ("c4", "gone", "accepted_offer", "2026-10-02T09:00:00"),
    ):
        execute(
            db,
            "INSERT INTO conversations (id, prospect_id, intent, status, updated_at) "
            "VALUES (?, ?, ?, 'open', ?)",
            (cid, pid, intent, at),
        )
    handed = {"tool": "create_site", "result": "https://sites.example.com/pat"}
    execute(db, "INSERT INTO settings (key, value) VALUES ('handoff:p1', ?)", (json.dumps(handed),))
    execute(db, "INSERT INTO settings (key, value) VALUES ('handoff:p2', 'not json')")
    with agent_client(tmp_path / "data") as agent:
        got = agent.get("/api/offers/accepted")
    assert got.status_code == 200
    accepted = got.json()["accepted"]
    assert [a["conversation_id"] for a in accepted] == ["c2", "c4", "c1"]
    by_id = {a["conversation_id"]: a for a in accepted}
    assert by_id["c1"]["handoff"] == handed
    assert by_id["c1"]["email"] == "pat@roofing.example.com"
    assert by_id["c1"]["first_name"] == "Pat" and by_id["c1"]["company"] == "Example Roofing"
    assert by_id["c2"]["handoff"] is None  # unreadable: shown as not handed off
    assert by_id["c4"]["email"] is None and by_id["c4"]["handoff"] is None  # person deleted


# ── GET /api/campaigns/{id}/report ──


def test_a_campaign_report_counts_what_is_in_the_database(env, env_client):
    db = env["db"]
    add_person(db, "p1", "pat@roofing.example.com", status="replied")
    add_person(db, "p2", "sam@gutters.example.com", status="contacted")
    add_person(db, "p3", "lee@vans.example.com", status="meeting")
    add_person(db, "p4", "kim@decks.example.com", status="new")
    add_person(db, "p9", "out@other.example.com", status="interested")  # not in this campaign
    add_campaign(db, "camp1", ["p1", "p2", "p3", "p4"], "2026-10-01 09:00:00", name="Roofers")
    add_campaign(db, "camp2", ["p9"], "2026-09-01 09:00:00", name="Older")
    for oid, pid, status, step in (
        ("o1", "p1", "sent", 1),
        ("o2", "p1", "sent", 2),
        ("o3", "p2", "sent", 1),
        ("o4", "p3", "pending_review", 1),
        ("o5", "p4", "approved", 1),
        ("o6", "p4", "cancelled", 2),
    ):
        add_outbox(db, oid, pid, status, step=step, campaign_id="camp1")
    add_outbox(db, "o9", "p9", "sent", campaign_id="camp2")
    for mid, pid in (("m1", "p3"), ("m2", "p3"), ("m9", "p9")):
        execute(db, "INSERT INTO meetings (id, prospect_id) VALUES (?, ?)", (mid, pid))
    report = env_client.get("/api/campaigns/camp1/report").json()
    assert report == {
        "id": "camp1",
        "name": "Roofers",
        "status": "active",
        "created_at": "2026-10-01 09:00:00",
        "people": 4,
        "reached": 2,
        "sent": 3,
        "waiting": 1,
        "scheduled": 1,
        "replied": 2,
        "meetings": 1,
        "reply_rate": 100,
    }
    assert env_client.get("/api/campaigns/latest/report").json()["id"] == "camp1"
    older = env_client.get("/api/campaigns/camp2/report").json()
    assert (older["people"], older["sent"], older["replied"], older["meetings"]) == (1, 1, 1, 1)


def test_an_empty_campaign_reports_zero_not_an_error(env, env_client):
    add_campaign(env["db"], "camp1", [], "2026-10-01 09:00:00")
    report = env_client.get("/api/campaigns/camp1/report").json()
    assert (report["people"], report["reached"], report["replied"], report["reply_rate"]) == (
        0,
        0,
        0,
        0,
    )


# ── GET /api/sellbird/logs ──


def test_the_log_shows_its_last_hundred_lines(env, env_client):
    log = env["db"].parent / "sellbird.log"
    log.write_text("".join(f"line {i}\n" for i in range(150)), encoding="utf-8")
    lines = env_client.get("/api/sellbird/logs").json()["lines"]
    assert len(lines) == 100 and lines[0] == "line 50" and lines[-1] == "line 149"


def test_no_log_yet_is_an_empty_list(env, env_client):
    assert env_client.get("/api/sellbird/logs").json() == {"lines": []}
