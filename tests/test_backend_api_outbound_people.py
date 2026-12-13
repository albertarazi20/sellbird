"""One person at a time, through the dashboard API: their deal, stage, a
booked meeting, an undone opt-out, a conversation's status and the
never-email list. Each test reads the rows the call wrote, and a refused call
must leave the database exactly as it was.

Everyone here is invented, at example.com addresses."""

import asyncio

import pytest

from sellbird.state import COLLEAGUE_REPLIED, MEETING_BOOKED, StateManager
from tests.helpers.backend_api_outbound import (
    add_outbox,
    add_person,
    agent_client,
    crash_tolerant,
    point_config_at,
    template_copy,
)
from tests.helpers.db import actions, execute, one, rows, setting, snapshot

OLD = "2026-01-01T00:00:00"


@pytest.fixture
def people(env, monkeypatch, tmp_path):
    """Pat and Sam at Example Roofing, Lee at Example Gutters. Config is a
    template copy, so event delivery reads nothing outside tmp_path."""
    folder = tmp_path / "checkout"
    folder.mkdir()
    point_config_at(monkeypatch, template_copy(folder))
    db = env["db"]
    for cid, name, domain in (
        ("co1", "Example Roofing", "roofing.example.com"),
        ("co2", "Example Gutters", "gutters.example.com"),
    ):
        execute(
            db, "INSERT INTO companies (id, name, domain) VALUES (?, ?, ?)", (cid, name, domain)
        )
    add_person(db, "p1", "pat@roofing.example.com", "contacted", company_id="co1", updated_at=OLD)
    add_person(
        db,
        "p2",
        "sam@roofing.example.com",
        "contacted",
        company_id="co1",
        first_name="Sam",
        updated_at=OLD,
    )
    add_person(
        db,
        "p3",
        "lee@gutters.example.com",
        "contacted",
        company_id="co2",
        first_name="Lee",
        company="Example Gutters",
        updated_at=OLD,
    )
    return db


def _person(db, pid="p1"):
    return one(db, "SELECT * FROM prospects WHERE id = ?", (pid,))


def _state(db):
    return StateManager(str(db))


# ── POST /api/prospects/{id}/deal ──


def test_a_deal_lands_on_the_person_and_is_logged_as_yours(people, env_client):
    r = env_client.post(
        "/api/prospects/p1/deal",
        json={"value": "2500.75", "next_step": "  Send the quote ", "notes": "Wants metal"},
    )
    assert r.json() == {
        "success": True,
        "deal": {"value": 2500, "next_step": "Send the quote", "notes": "Wants metal"},
    }
    row = _person(people)
    assert (row["deal_value"], row["next_step"], row["deal_notes"]) == (
        2500,
        "Send the quote",
        "Wants metal",
    )
    assert row["updated_at"] != OLD
    assert actions(people, "deal_updated") == [("deal_updated", "you", {"prospect_id": "p1"})]

    # Only what is sent changes.
    env_client.post("/api/prospects/p1/deal", json={"notes": "Call after lunch"})
    row = _person(people)
    assert (row["deal_value"], row["next_step"], row["deal_notes"]) == (
        2500,
        "Send the quote",
        "Call after lunch",
    )
    assert _person(people, "p2")["deal_value"] in (None, 0)


def test_a_deal_value_stops_at_a_billion(people, env_client):
    assert env_client.post("/api/prospects/p1/deal", json={"value": 5e12}).json()["success"]
    assert _person(people)["deal_value"] == 1_000_000_000


def test_the_agents_deal_change_is_logged_as_the_agents(people, tmp_path):
    with agent_client(tmp_path / "data") as agent:
        r = agent.post("/api/prospects/p1/deal", json={"next_step": "Book a site visit"})
    assert r.json()["success"] is True
    assert _person(people)["next_step"] == "Book a site visit"
    assert actions(people, "deal_updated") == [("deal_updated", "agent", {"prospect_id": "p1"})]


@pytest.mark.parametrize(
    "pid, body, status",
    [
        ("p1", {"value": "lots"}, 400),
        ("p1", {"value": -5}, 400),
        ("p1", {"value": None, "next_step": None}, 400),
        ("p1", ["value", 5], 400),
        ("nobody", {"value": 1}, 404),
    ],
)
def test_a_refused_deal_changes_nothing(people, env_client, pid, body, status):
    before = snapshot(people)
    r = env_client.post(f"/api/prospects/{pid}/deal", json=body)
    assert r.status_code == status and r.json()["success"] is False
    assert snapshot(people) == before


@pytest.mark.parametrize("value", ["inf", "1e999"])
def test_a_deal_value_no_number_can_hold_is_refused(people, env, value):
    before = snapshot(people)
    with crash_tolerant(env["token"]) as c:
        r = c.post("/api/prospects/p1/deal", json={"value": value})
    assert r.status_code == 400
    assert snapshot(people) == before


# ── POST /api/prospects/{id}/stage ──


def test_moving_a_person_writes_the_stage_its_history_and_an_event(people, env_client):
    r = env_client.post(
        "/api/prospects/p1/stage", json={"stage": "Proposal", "reason": "sent the quote"}
    ).json()
    assert r["success"] is True and r["stage"] == "proposal" and r["changed"] is True
    row = _person(people)
    assert row["stage"] == "proposal" and row["stage_changed_at"]
    [event] = rows(people, "SELECT * FROM stage_events")
    assert (event["prospect_id"], event["from_stage"], event["to_stage"]) == (
        "p1",
        "new",
        "proposal",
    )
    assert (event["changed_by"], event["reason"]) == ("you", "sent the quote")
    [logged] = actions(people, "stage_change")
    assert logged.agent == "user" and logged.details["by"] == "you"
    assert logged.details["to"] == "proposal"
    assert [e["type"] for e in rows(people, "SELECT type FROM events")] == ["stage.changed"]

    # The same stage again changes nothing and records nothing.
    again = env_client.post("/api/prospects/p1/stage", json={"stage": "proposal"}).json()
    assert again["changed"] is False and again["change"] is None
    assert len(rows(people, "SELECT id FROM stage_events")) == 1
    assert len(rows(people, "SELECT id FROM events")) == 1


def test_the_agent_moving_someone_is_recorded_as_the_agent(people, tmp_path):
    with agent_client(tmp_path / "data") as agent:
        r = agent.post("/api/prospects/p3/stage", json={"stage": "won", "reason": "signed"})
    assert r.json()["changed"] is True
    [event] = rows(people, "SELECT changed_by, to_stage FROM stage_events")
    assert event == {"changed_by": "agent", "to_stage": "won"}
    assert _person(people, "p3")["stage"] == "won"


@pytest.mark.parametrize(
    "pid, body, status",
    [
        ("p1", {"stage": "closed"}, 400),
        ("p1", {}, 400),
        ("p1", ["proposal"], 400),
        ("nobody", {"stage": "won"}, 404),
    ],
)
def test_a_refused_stage_move_changes_nothing(people, env_client, pid, body, status):
    before = snapshot(people)
    r = env_client.post(f"/api/prospects/{pid}/stage", json=body)
    assert r.status_code == status
    assert snapshot(people) == before


# ── POST /api/prospects/{id}/meeting ──


def _queue(db):
    add_outbox(db, "o1", "p1", "pending_review", step=2)
    add_outbox(db, "o2", "p1", "approved", step=3)
    add_outbox(db, "o3", "p1", "sent", step=1)
    add_outbox(db, "o4", "p2", "pending_review", to_email="sam@roofing.example.com")
    add_outbox(db, "o5", "p2", "approved", kind="reply", to_email="sam@roofing.example.com")
    add_outbox(db, "o6", "p3", "pending_review", to_email="lee@gutters.example.com")


def _outbox(db):
    return {r["id"]: (r["status"], r["error"]) for r in rows(db, "SELECT * FROM outbox")}


def test_a_booking_stops_email_to_them_and_their_colleagues(people, env_client):
    _queue(people)
    r = env_client.post(
        "/api/prospects/p1/meeting", json={"starts_at": "2026-11-03T15:00Z", "note": "On site"}
    ).json()
    assert r["success"] is True and r["meeting"]["cancelled"] == 3
    [meeting] = rows(people, "SELECT * FROM meetings")
    assert meeting["prospect_id"] == "p1" and meeting["status"] == "booked"
    assert meeting["starts_at"] == "2026-11-03T15:00:00+00:00"
    assert (meeting["note"], meeting["recorded_by"]) == ("On site", "you")
    row = _person(people)
    assert (row["status"], row["stage"]) == ("meeting", "meeting_booked")
    assert _outbox(people) == {
        "o1": ("cancelled", MEETING_BOOKED),
        "o2": ("cancelled", MEETING_BOOKED),
        "o3": ("sent", ""),
        "o4": ("cancelled", f"{COLLEAGUE_REPLIED} (Pat Example)"),
        "o5": ("approved", ""),  # a reply Sam is owed still goes
        "o6": ("pending_review", ""),  # another company
    }
    assert setting(people, "company_stop:p1") == "Pat Example"
    assert {e["type"] for e in rows(people, "SELECT type FROM events")} == {
        "meeting.booked",
        "stage.changed",
    }
    [logged] = actions(people, "meeting_booked")
    assert logged.agent == "user" and logged.details["cancelled"] == 3
    assert logged.details["by"] == "you"


def test_the_agent_recording_a_meeting_is_named_on_it(people, tmp_path):
    with agent_client(tmp_path / "data") as agent:
        assert agent.post("/api/prospects/p3/meeting", json={}).json()["success"] is True
    [meeting] = rows(people, "SELECT recorded_by, starts_at FROM meetings")
    assert meeting == {"recorded_by": "agent", "starts_at": None}


def test_no_meeting_is_recorded_for_someone_who_opted_out(people, env_client):
    _queue(people)
    execute(people, "UPDATE prospects SET status = 'opted_out', stage = 'lost' WHERE id = 'p1'")
    before = snapshot(people)
    r = env_client.post("/api/prospects/p1/meeting", json={"note": "They called back"})
    assert r.status_code == 409
    assert r.json() == {
        "success": False,
        "message": "They opted out, so no meeting is recorded for them.",
    }
    assert snapshot(people) == before


@pytest.mark.parametrize(
    "pid, body, status",
    [("p1", {"starts_at": "next Tuesday"}, 400), ("nobody", {}, 404)],
)
def test_a_refused_meeting_changes_nothing(people, env_client, pid, body, status):
    _queue(people)
    before = snapshot(people)
    assert env_client.post(f"/api/prospects/{pid}/meeting", json=body).status_code == status
    assert snapshot(people) == before


# ── POST /api/prospects/{id}/opt-out/undo ──


def _opted_out(db):
    execute(db, "UPDATE prospects SET status = 'opted_out', stage = 'lost' WHERE id = 'p1'")
    for kind, value, reason in (
        ("address", "pat@roofing.example.com", "opted_out"),
        ("domain", "roofing.example.com", "manual"),
        ("address", "sam@roofing.example.com", "opted_out"),
    ):
        execute(
            db,
            "INSERT INTO suppressions (id, kind, value, reason) VALUES (?, ?, ?, ?)",
            (f"s-{value}", kind, value, reason),
        )


def test_undoing_an_opt_out_lifts_only_their_opt_out(people, env_client):
    _opted_out(people)
    r = env_client.post("/api/prospects/p1/opt-out/undo", json={"confirm": True})
    assert r.json() == {"success": True, "status": "replied"}
    assert sorted((s["kind"], s["value"]) for s in rows(people, "SELECT * FROM suppressions")) == [
        ("address", "sam@roofing.example.com"),
        ("domain", "roofing.example.com"),
    ]
    assert setting(people, "review_next_reply:p1") == "1"  # its next reply waits for you
    row = _person(people)
    assert (row["status"], row["stage"]) == ("replied", "talking")
    [event] = rows(people, "SELECT from_stage, to_stage, changed_by FROM stage_events")
    assert event == {"from_stage": "lost", "to_stage": "talking", "changed_by": "you"}
    [logged] = actions(people, "opt_out_undone")
    assert logged.agent == "dashboard"
    assert logged.details["prospect_email"] == "pat@roofing.example.com"


def test_an_undo_for_someone_still_in_touch_writes_nothing(people, env_client):
    before = snapshot(people)
    r = env_client.post("/api/prospects/p1/opt-out/undo", json={"confirm": True})
    assert r.status_code == 409 and r.json()["message"] == "This person isn't opted out."
    assert snapshot(people) == before


def test_the_agent_cannot_undo_an_opt_out(people, tmp_path):
    _opted_out(people)
    before = snapshot(people)
    with agent_client(tmp_path / "data") as agent:
        r = agent.post("/api/prospects/p1/opt-out/undo", json={"confirm": True})
    assert r.status_code == 403
    assert snapshot(people) == before


# ── POST /api/conversations/{id}/status ──


def test_closing_a_conversation_is_stored_and_logged(people, env_client):
    execute(
        people,
        "INSERT INTO conversations (id, prospect_id, status, updated_at) "
        "VALUES ('c1', 'p1', 'open', ?)",
        (OLD,),
    )
    r = env_client.post("/api/conversations/c1/status", json={"status": "closed"})
    assert r.json() == {"success": True, "status": "closed"}
    convo = one(people, "SELECT status, updated_at FROM conversations WHERE id = 'c1'")
    assert convo["status"] == "closed" and convo["updated_at"] != OLD
    assert actions(people, "conversation_status") == [
        (
            "conversation_status",
            "dashboard",
            {"conversation_id": "c1", "from": "open", "to": "closed"},
        )
    ]


@pytest.mark.parametrize(
    "cid, body, status",
    [
        ("c1", {"status": "needs_human"}, 400),
        ("c1", {"state": "closed"}, 400),
        ("c1", ["closed"], 400),
        ("nope", {"status": "closed"}, 404),
    ],
)
def test_a_refused_conversation_status_changes_nothing(people, env_client, cid, body, status):
    execute(
        people, "INSERT INTO conversations (id, prospect_id, status) VALUES ('c1', 'p1', 'open')"
    )
    before = snapshot(people)
    assert env_client.post(f"/api/conversations/{cid}/status", json=body).status_code == status
    assert snapshot(people) == before


# ── POST /api/suppressions ──


def test_a_suppression_is_stored_with_where_it_came_from(people, env_client):
    r = env_client.post("/api/suppressions", json={"value": "  Pat@Roofing.Example.com "})
    assert r.json() == {
        "success": True,
        "added": True,
        "kind": "address",
        "value": "pat@roofing.example.com",
    }
    r = env_client.post(
        "/api/suppressions", json={"value": "https://www.Gutters.example.com/contact"}
    )
    assert r.json()["kind"] == "domain" and r.json()["value"] == "gutters.example.com"
    stored = sorted(
        (s["kind"], s["value"], s["reason"], s["source"])
        for s in rows(people, "SELECT * FROM suppressions")
    )
    assert stored == [
        ("address", "pat@roofing.example.com", "manual", "dashboard"),
        ("domain", "gutters.example.com", "manual", "dashboard"),
    ]
    state = _state(people)
    assert asyncio.run(state.is_suppressed("lee@mail.gutters.example.com")) == "manual"
    assert asyncio.run(state.is_suppressed("sam@roofing.example.com")) is None


@pytest.mark.parametrize("value", ["", "   ", "x" * 255, "not an address", "localhost"])
def test_a_suppression_that_names_nothing_is_refused(people, env_client, value):
    r = env_client.post("/api/suppressions", json={"value": value})
    assert r.status_code == 400 and r.json()["success"] is False
    assert rows(people, "SELECT * FROM suppressions") == []


@pytest.mark.parametrize(
    "pasted, protected",
    [
        ("mailto:pat@roofing.example.com", "pat@roofing.example.com"),
        ("Pat Example <pat@roofing.example.com>", "pat@roofing.example.com"),
        ("@roofing.example.com", "sam@roofing.example.com"),
    ],
)
def test_a_pasted_entry_protects_what_it_names(people, env_client, pasted, protected):
    """What a browser or a mail client copies. Each answer says it was added,
    so it has to protect the person it names (see gate.do_not_contact_entry)."""
    r = env_client.post("/api/suppressions", json={"value": pasted})
    assert r.json()["success"] is True
    assert asyncio.run(_state(people).is_suppressed(protected)) == "manual"


@pytest.mark.parametrize("value", ["pat@", "@"])
def test_an_address_with_no_domain_is_refused(people, env_client, value):
    r = env_client.post("/api/suppressions", json={"value": value})
    assert r.status_code == 400
    assert rows(people, "SELECT * FROM suppressions") == []


def test_removing_one_entry_leaves_the_others(people, env_client):
    for value in ("pat@roofing.example.com", "gutters.example.com"):
        env_client.post("/api/suppressions", json={"value": value})
    [pat] = rows(people, "SELECT id FROM suppressions WHERE kind = 'address'")
    assert env_client.post(f"/api/suppressions/{pat['id']}/remove").json() == {"success": True}
    left = rows(people, "SELECT kind, value FROM suppressions")
    assert left == [{"kind": "domain", "value": "gutters.example.com"}]
    gone = env_client.post("/api/suppressions/nope/remove")
    assert gone.status_code == 404 and gone.json()["message"] == "That entry is already gone."
    assert rows(people, "SELECT kind, value FROM suppressions") == left
