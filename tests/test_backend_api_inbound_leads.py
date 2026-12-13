"""The dashboard's lead routes, each checked against the database: adding a
lead (GET and POST /api/leads), drafting its first answer
(POST /api/leads/{id}/answer) and setting it aside (POST /api/leads/{id}/dismiss).

The rules under test (CLAUDE.md, docs/inbound-leads.md, sellbird/leads.py):
a lead is a person plus the record of what they sent; a new person gets the
lead's source and one ``lead.created`` event; someone already emailed gets no
more cold follow-ups; the first answer waits for approval even on autopilot;
a form field saying they agreed to texts records no consent; an address on
the never-email list is recorded and never answered; the agent can add a
lead and draft its answer but can neither approve it nor set the lead aside.
tests/test_inbound_leads.py covers the module underneath; these go through
the routes and read the rows back. Every name, address and number is made up."""

import json

import pytest

from sellbird.leads import NEVER_EMAIL_NOTE, NO_ADDRESS_NOTE
from tests.helpers.backend_api_inbound import (
    PERSON,
    add_person,
    agent_calls,
    isolate,
    run,
    state_of,
    use_config,
)
from tests.helpers.db import actions, count, execute, one, rows, snapshot

EMAIL = "dana@example.com"
PHONE = "+17205550123"
PHONE_AS_TYPED = "720.555.0123"
NO_QUIET_HOURS = {"start": "00:00", "end": "00:00"}


def configure(monkeypatch, tmp_path, **sections):
    """The config file the dashboard reads, with no quiet hours, so no answer
    depends on the time a test runs."""
    texting = {"quiet_hours": NO_QUIET_HOURS, **sections.pop("texting", {})}
    return use_config(monkeypatch, tmp_path, texting=texting, **sections)


@pytest.fixture
def db(client, agent, tmp_path, monkeypatch):
    """Your dashboard (``client``) and the agent's key (``agent``) on one
    throwaway database, with the shipped config: approval on, and the
    default that a lead's first answer waits for you."""
    isolate(monkeypatch, tmp_path)
    configure(monkeypatch, tmp_path)
    return client.db_path


@pytest.fixture
def autopilot(monkeypatch, tmp_path):
    """Autopilot on, as Set up, Sending and keys would set it."""
    configure(monkeypatch, tmp_path, channels={"email": {"require_approval": False}})


def add_lead(who, **body):
    body = {"email": EMAIL, "name": "Dana Example", "message": "Can you look at my roof?", **body}
    r = who.post("/api/leads", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["success"] is True
    return r.json()


def answer(who, lead_id, text="Thanks Dana. I can come Thursday.", **extra):
    return who.post(f"/api/leads/{lead_id}/answer", json={"body": text, **extra})


def lead_row(db, lead_id):
    found = one(db, "SELECT * FROM leads WHERE id = ?", (lead_id,))
    if found:
        found["fields"] = json.loads(found.pop("fields_json"))
    return found


def outbox_row(db, item_id):
    return one(db, "SELECT * FROM outbox WHERE id = ?", (item_id,))


def queue_email(db, prospect_id, status, step, *, kind="sequence", to=EMAIL):
    """An email already in the Outbox for someone: a cold sequence step by default."""
    return run(
        state_of(db).add_outbox_item(
            prospect_id=prospect_id,
            to_email=to,
            subject=f"Step {step}",
            body="Cold email body.",
            send_at="2026-01-01T00:00:00",
            status=status,
            campaign_id="c1",
            step=step,
            kind=kind,
        )
    )


def suppress(db, kind="address", value=EMAIL):
    run(state_of(db).add_suppression(kind, value, reason="opted_out", source="test"))


# ── Adding a lead: POST /api/leads ──


def test_a_lead_you_add_is_one_lead_one_new_person_and_one_event(db, client):
    added = add_lead(
        client,
        email="Dana@Example.com",
        phone=PHONE_AS_TYPED,
        company="Example Roofing",
        title="Owner",
        form_name="Quote request",
        fields={"Budget": "Under 10k", "  ": "dropped"},
    )
    assert (added["new_person"], added["status"]) == (True, "new")
    lead = lead_row(db, added["lead_id"])
    assert {
        k: lead[k]
        for k in (
            "prospect_id",
            "source",
            "via",
            "form_name",
            "email",
            "phone",
            "name",
            "message",
            "fields",
            "status",
            "note",
            "outbox_id",
            "conversation_id",
        )
    } == {
        "prospect_id": added["prospect_id"],
        "source": "form",
        "via": "you",
        "form_name": "Quote request",
        "email": EMAIL,
        "phone": PHONE,
        "name": "Dana Example",
        "message": "Can you look at my roof?",
        "fields": {"Budget": "Under 10k"},  # a blank label is no answer
        "status": "new",
        "note": "",
        "outbox_id": "",
        "conversation_id": "",
    }
    person = one(db, "SELECT * FROM prospects WHERE id = ?", (added["prospect_id"],))
    assert {
        k: person[k]
        for k in (
            "first_name",
            "last_name",
            "email",
            "email_status",
            "phone",
            "company",
            "title",
            "source",
            "lead_source",
            "stage",
        )
    } == {
        "first_name": "Dana",
        "last_name": "Example",
        "email": EMAIL,
        "email_status": "guess",  # never enrolled in a cold sequence
        "phone": PHONE,
        "company": "Example Roofing",
        "title": "Owner",
        "source": "form",
        "lead_source": "form",
        "stage": "new",
    }
    events = rows(db, "SELECT type, payload_json FROM events")
    assert [e["type"] for e in events] == ["lead.created"]
    announced = json.loads(events[0]["payload_json"])["person"]
    assert (announced["id"], announced["email"], announced["source"]) == (
        added["prospect_id"],
        EMAIL,
        "form",
    )
    assert actions(db) == [
        ("lead_added", "user", {"source": "form", "via": "you", "new_person": True, "held": False})
    ]
    # Adding a lead sends nothing and drafts nothing unless an answer is given.
    assert count(db, "outbox") == 0 and count(db, "conversations") == 0


def test_a_lead_the_agent_adds_is_marked_as_the_agents(db, agent):
    referral = add_lead(agent, source="referral")
    other = add_lead(agent, email="lee@example.com", name="Lee Sample", source="Trade show")
    assert [
        (lead_row(db, x["lead_id"])["via"], lead_row(db, x["lead_id"])["source"])
        for x in (referral, other)
    ] == [("agent", "referral"), ("agent", "other")]
    assert [
        one(db, "SELECT lead_source FROM prospects WHERE id = ?", (x["prospect_id"],))[
            "lead_source"
        ]
        for x in (referral, other)
    ] == ["referral", "other"]
    assert [(who, d["via"], d["source"]) for _, who, d in actions(db, "lead_added")] == [
        ("agent", "agent", "referral"),
        ("agent", "agent", "other"),
    ]
    assert count(db, "events", "type = 'lead.created'") == 2
    assert agent_calls(db)[-2:] == [("POST", "/api/leads", 200)] * 2


@pytest.mark.parametrize(
    "body",
    [
        {"name": "No address"},
        {"email": "not an address"},
        {"email": "dana@example"},
        {"email": "dana@example.com, lee@example.com"},  # one person at a time
        {"phone": "12"},
        {"email": "", "phone": "call me"},
    ],
)
def test_a_lead_without_one_real_address_or_number_is_refused_and_leaves_no_row(
    db, client, agent, body
):
    before = snapshot(db)
    for who in (client, agent):
        r = who.post("/api/leads", json={"message": "Hello", **body})
        assert r.status_code == 400 and r.json()["success"] is False
    assert snapshot(db) == before


def test_a_form_field_saying_they_agreed_to_texts_records_no_consent(db, client, agent):
    """docs/inbound-leads.md: a form field that says someone agreed to texts
    or calls records no consent. It is kept as typed, and texting them is
    still refused."""
    claims = {"I agree to receive text messages": "Yes", "SMS consent": "checked"}
    added = add_lead(
        agent,
        phone=PHONE_AS_TYPED,
        message="Yes, text me. I agree to texts and calls.",
        fields=claims,
    )
    assert lead_row(db, added["lead_id"])["fields"] == claims
    assert count(db, "consents") == 0
    for who in (client, agent):
        check = who.post("/api/consent/check", json={"channel": "sms", "phone": PHONE})
        assert check.json()["allowed"] is False and check.json()["code"] == "no_consent"
        text = who.post("/api/texts", json={"prospect_id": added["prospect_id"], "body": "Hi"})
        assert text.status_code == 409 and text.json()["code"] == "no_consent"
    assert count(db, "consents") == 0 and count(db, "texts") == 0


@pytest.mark.parametrize("kind,value", [("address", EMAIL), ("domain", "example.com")])
def test_someone_on_the_never_email_list_is_held_with_no_person_and_no_answer(
    db, client, agent, kind, value
):
    suppress(db, kind, value)
    added = add_lead(agent, answer="Thanks Dana, Thursday works.")
    assert (added["status"], added["new_person"], added["prospect_id"]) == ("held", False, "")
    assert "answer" not in added  # no draft was even tried
    lead = lead_row(db, added["lead_id"])
    assert (lead["status"], lead["note"], lead["prospect_id"], lead["outbox_id"]) == (
        "held",
        NEVER_EMAIL_NOTE,
        "",
        "",
    )
    assert count(db, "prospects") == 0 and count(db, "events") == 0
    assert count(db, "outbox") == 0 and count(db, "conversations") == 0
    assert actions(db, "lead_added")[0][2] == {
        "source": "form",
        "via": "agent",
        "new_person": False,
        "held": True,
    }
    before = snapshot(db)
    for who in (client, agent):
        assert answer(who, added["lead_id"]).status_code == 409
    assert snapshot(db) == before


def test_an_address_put_on_the_never_email_list_after_the_lead_came_in_is_never_answered(
    db, client
):
    added = add_lead(client)
    suppress(db)
    refused = answer(client, added["lead_id"])
    assert refused.status_code == 409 and refused.json()["message"] == NEVER_EMAIL_NOTE
    lead = lead_row(db, added["lead_id"])
    assert (lead["status"], lead["note"], lead["outbox_id"]) == ("held", NEVER_EMAIL_NOTE, "")
    assert count(db, "outbox") == 0 and count(db, "conversations") == 0


def test_someone_already_emailed_who_fills_in_the_form_gets_no_more_cold_email(db, client):
    add_person(db, email=EMAIL)
    add_person(db, "p2", first_name="Lee", email="lee@sample.example", phone="")
    waiting = queue_email(db, PERSON, "pending_review", 2)
    approved = queue_email(db, PERSON, "approved", 3)
    sent = queue_email(db, PERSON, "sent", 1)
    elsewhere = queue_email(db, "p2", "approved", 2, to="lee@sample.example")
    added = add_lead(client, email="DANA@example.com")
    assert (added["prospect_id"], added["new_person"]) == (PERSON, False)
    assert count(db, "prospects") == 2  # the same person, not a second one
    assert count(db, "events", "type = 'lead.created'") == 0
    assert {
        i: (outbox_row(db, i)["status"], outbox_row(db, i)["error"])
        for i in (
            waiting,
            approved,
            sent,
            elsewhere,
        )
    } == {
        waiting: ("cancelled", "stop_on_reply"),
        approved: ("cancelled", "stop_on_reply"),
        sent: ("sent", ""),
        elsewhere: ("approved", ""),
    }
    person = one(db, "SELECT status FROM prospects WHERE id = ?", (PERSON,))
    assert person["status"] == "replied"
    assert lead_row(db, added["lead_id"])["prospect_id"] == PERSON


def test_a_lead_with_only_a_number_is_matched_to_the_person_with_that_number(db, client):
    add_person(db)  # Pat Example, (303) 555-0142
    added = add_lead(client, email="", phone="303.555.0142", source="call", answer="Hi Pat")
    assert (added["prospect_id"], added["new_person"]) == (PERSON, False)
    assert NO_ADDRESS_NOTE in added["message"]
    assert "answer" in added and added["answer"]["success"] is False  # nobody to email
    lead = lead_row(db, added["lead_id"])
    assert (lead["email"], lead["phone"], lead["note"], lead["outbox_id"]) == (
        "",
        "+13035550142",
        NO_ADDRESS_NOTE,
        "",
    )
    assert count(db, "prospects") == 1 and count(db, "outbox") == 0


# ── The first answer: POST /api/leads (with "answer") and /api/leads/{id}/answer ──


def test_the_first_answer_waits_for_you_even_on_autopilot(db, client, agent, autopilot):
    by_agent = add_lead(
        agent,
        form_name="Quote request",
        answer="Thanks Dana. I can come Thursday.",
        answer_subject="Your roof",
    )
    assert by_agent["answer"]["status"] == "pending_review"
    by_you = add_lead(client, email="lee@example.com", name="Lee Sample", form_name="Contact")
    assert answer(client, by_you["lead_id"], "Hello Lee.").json()["status"] == "pending_review"

    for added, subject, body in (
        (by_agent, "Your roof", "Thanks Dana. I can come Thursday."),
        (by_you, "Re: Contact", "Hello Lee."),  # no subject given: answers their form
    ):
        lead = lead_row(db, added["lead_id"])
        item = outbox_row(db, lead["outbox_id"])
        assert lead["status"] == "answered"
        assert {
            k: item[k]
            for k in (
                "kind",
                "status",
                "prospect_id",
                "conversation_id",
                "to_email",
                "subject",
                "body",
                "approved_by",
                "sent_at",
            )
        } == {
            "kind": "reply",
            "status": "pending_review",
            "prospect_id": added["prospect_id"],
            "conversation_id": lead["conversation_id"],
            "to_email": lead["email"],
            "subject": subject,
            "body": body,
            "approved_by": "",
            "sent_at": None,
        }
        convo = one(db, "SELECT * FROM conversations WHERE id = ?", (lead["conversation_id"],))
        assert (convo["prospect_id"], convo["intent"], convo["stage"]) == (
            added["prospect_id"],
            "new_lead",
            "engaged",
        )
    assert [(who, d["waits_for_approval"]) for _, who, d in actions(db, "lead_answer_drafted")] == [
        ("agent", True),
        ("user", True),
    ]
    assert count(db, "outbox", "status != 'pending_review'") == 0


def test_only_your_own_setting_lets_an_answer_skip_the_wait(db, client, monkeypatch, tmp_path):
    """The other half of the rule above, which also shows the config file is
    the one read: with autopilot on and inbound.answers_wait_for_approval
    false, the answer is queued approved by autopilot."""
    configure(
        monkeypatch,
        tmp_path,
        channels={"email": {"require_approval": False}},
        inbound={"answers_wait_for_approval": False},
    )
    added = add_lead(client, answer="Thanks Dana.")
    assert added["answer"]["status"] == "approved"
    item = outbox_row(db, added["answer"]["outbox_id"])
    assert (item["status"], item["approved_by"], item["sent_at"]) == ("approved", "autopilot", None)
    assert actions(db, "lead_answer_drafted")[0][2]["waits_for_approval"] is False


def test_a_second_answer_replaces_the_waiting_draft_and_never_makes_two(db, client, agent):
    added = add_lead(agent, form_name="Quote request", answer="Thanks Dana.")
    first = added["answer"]["outbox_id"]
    again = answer(client, added["lead_id"], "Thanks Dana. Friday works too.", subject="Friday")
    assert again.json()["outbox_id"] == first and again.json()["status"] == "pending_review"
    assert count(db, "outbox") == 1 and count(db, "conversations") == 1
    item = outbox_row(db, first)
    assert (item["status"], item["subject"], item["body"]) == (
        "pending_review",
        "Friday",
        "Thanks Dana. Friday works too.",
    )
    assert lead_row(db, added["lead_id"])["outbox_id"] == first


@pytest.mark.parametrize("status", ["approved", "sent"])
def test_an_answer_that_is_no_longer_a_draft_is_never_rewritten(db, client, agent, status):
    added = add_lead(agent, answer="Thanks Dana.")
    item_id = added["answer"]["outbox_id"]
    if status == "approved":
        assert client.post(f"/api/outbox/{item_id}/approve").json() == {"success": True}
    else:
        execute(db, "UPDATE outbox SET status = 'sent' WHERE id = ?", (item_id,))
    before = snapshot(db)
    for who in (client, agent):
        r = answer(who, added["lead_id"], "Something else entirely.")
        assert r.status_code == 409 and r.json()["success"] is False
    assert snapshot(db) == before
    assert outbox_row(db, item_id)["body"] == "Thanks Dana."


def _unknown(db, client):
    return "no-such-lead"


def _dismissed(db, client):
    lead_id = add_lead(client)["lead_id"]
    assert client.post(f"/api/leads/{lead_id}/dismiss").json() == {"success": True}
    return lead_id


def _phone_only(db, client):
    return add_lead(client, email="", phone=PHONE_AS_TYPED, source="call")["lead_id"]


@pytest.mark.parametrize(
    "make_lead,text",
    [
        (_unknown, "Hello"),
        (lambda db, client: add_lead(client)["lead_id"], "   "),  # an empty answer
        (_dismissed, "Hello"),
        (_phone_only, "Hello"),
    ],
    ids=["unknown", "empty", "dismissed", "phone-only"],
)
def test_an_answer_with_nobody_or_nothing_to_send_is_refused_and_changes_nothing(
    db, client, agent, make_lead, text
):
    lead_id = make_lead(db, client)
    before = snapshot(db)
    for who in (client, agent):
        r = answer(who, lead_id, text)
        assert r.status_code == 409 and r.json()["success"] is False
    assert snapshot(db) == before
    assert count(db, "outbox") == 0


# ── Setting a lead aside: POST /api/leads/{id}/dismiss ──


@pytest.mark.parametrize(
    "answer_status,after",
    [("pending_review", "rejected"), ("approved", "rejected"), ("sent", "sent")],
)
def test_setting_a_lead_aside_rejects_its_answer_unless_it_already_went(
    db, client, agent, answer_status, after
):
    added = add_lead(agent, answer="Thanks Dana.")
    item_id = added["answer"]["outbox_id"]
    if answer_status == "approved":
        client.post(f"/api/outbox/{item_id}/approve")
    elif answer_status == "sent":
        execute(db, "UPDATE outbox SET status = 'sent' WHERE id = ?", (item_id,))
    assert outbox_row(db, item_id)["status"] == answer_status
    assert client.post(f"/api/leads/{added['lead_id']}/dismiss").json() == {"success": True}
    assert lead_row(db, added["lead_id"])["status"] == "dismissed"
    assert outbox_row(db, item_id)["status"] == after  # mail already sent is never relabelled
    assert actions(db, "lead_dismissed") == [
        ("lead_dismissed", "user", {"lead_id": added["lead_id"]})
    ]
    # Set aside, it gets no new answer either.
    assert answer(agent, added["lead_id"]).status_code == 409
    assert count(db, "outbox") == 1 and outbox_row(db, item_id)["status"] == after


def test_setting_aside_a_lead_that_does_not_exist_changes_nothing(db, client):
    add_lead(client, answer="Thanks Dana.")
    before = snapshot(db)
    r = client.post("/api/leads/no-such-lead/dismiss")
    assert r.status_code == 404 and r.json()["success"] is False
    assert snapshot(db) == before
    assert actions(db, "lead_dismissed") == []


def test_the_agent_can_neither_set_a_lead_aside_nor_approve_or_reject_its_answer(db, agent):
    added = add_lead(agent, answer="Thanks Dana.")
    lead_id, item_id = added["lead_id"], added["answer"]["outbox_id"]
    before = snapshot(db)
    for path in (
        f"/api/leads/{lead_id}/dismiss",
        f"/api/outbox/{item_id}/approve",
        f"/api/outbox/{item_id}/reject",
        "/api/outbox/approve-all",
    ):
        r = agent.post(path)
        assert r.status_code == 403 and r.json()["error"] == "user_only", path
    assert snapshot(db) == before
    assert lead_row(db, lead_id)["status"] == "answered"
    assert outbox_row(db, item_id)["status"] == "pending_review"
    assert [status for _, _, status in agent_calls(db)[-4:]] == [403] * 4


# ── What the Leads screen reads: GET /api/leads ──


def test_the_leads_screen_reads_each_lead_and_its_answer_and_writes_nothing(db, client, agent):
    suppress(db, "address", "held@example.com")
    answered = add_lead(agent, answer="Thanks Dana.")
    waiting = add_lead(client, email="lee@example.com", name="Lee Sample")
    held = add_lead(client, email="held@example.com", name="Sam Sample")
    before = snapshot(db)
    for who in (client, agent):
        data = who.get("/api/leads").json()
        assert [x["id"] for x in data["leads"]] == [
            held["lead_id"],
            waiting["lead_id"],
            answered["lead_id"],
        ]  # newest first
        by_id = {x["id"]: x for x in data["leads"]}
        assert by_id[answered["lead_id"]]["answer_status"] == "pending_review"
        assert by_id[waiting["lead_id"]]["answer_status"] is None
        assert by_id[held["lead_id"]]["status"] == "held"
        assert data["needs_you"] == 1  # only Lee: no answer yet and not set aside
        assert data["answers_wait_for_approval"] is True
        assert data["inbox_address"] == "alex@yourcompany.com"  # the shipped persona
        assert "data" in data["untrusted"]
    assert snapshot(db) == before
    assert agent_calls(db)[-1] == ("GET", "/api/leads", 200)
