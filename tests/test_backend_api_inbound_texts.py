"""The dashboard's texting routes, each checked against the database: drafting
a text, approving and rejecting it, recording a yes or a no, asking the
consent check, and the do-not-contact list for numbers.

The rules under test (CLAUDE.md, docs/texting.md): a text only goes to someone
with a stored yes; a yes is recorded one person at a time, by you, with how
they agreed; the agent can draft and ask the check but never approve or record
a yes; a STOP is undone only by the person who sent it; someone who opted out
of email is not texted. No test reaches Twilio: FakeTwilio records what would
have been sent. Every name and number here is made up."""

from datetime import UTC, datetime, timedelta

import pytest

from sellbird.integrations import twilio
from tests.helpers.backend_api_inbound import (
    PERSON,
    PHONE,
    PHONE_AS_TYPED,
    add_person,
    add_yes,
    agent_calls,
    isolate,
    run,
    state_of,
    use_config,
)
from tests.helpers.db import actions, count, execute, one, rows, snapshot

OTHER_PHONE = "+17205550199"
NO_QUIET_HOURS = {"start": "00:00", "end": "00:00"}


class FakeTwilio:
    """Stands in for the user's Twilio account: records each text."""

    def __init__(self):
        self.sent = []

    async def send(self, to, body):
        self.sent.append((to, body))
        return {"sid": f"SM{len(self.sent)}", "status": "queued"}

    async def inbound_since(self, since=None, limit=50):
        return []


@pytest.fixture
def db(client, agent, tmp_path, monkeypatch):
    """Your dashboard (``client``) and the agent's key (``agent``) on one
    throwaway database, with Pat Example (p1) in People. Texting is off, as
    in a fresh config, and no Twilio key is set. Quiet hours that start and
    end at the same minute are none at all, so no answer depends on the time
    a test runs; the quiet-hours test sets its own."""
    isolate(monkeypatch, tmp_path)
    use_config(monkeypatch, tmp_path, texting={"quiet_hours": NO_QUIET_HOURS})
    for key in (
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "TWILIO_FROM_NUMBER",
        "TWILIO_MESSAGING_SERVICE_SID",
    ):
        monkeypatch.delenv(key, raising=False)
    add_person(client.db_path)
    return client.db_path


def texting_on(monkeypatch, tmp_path, quiet=NO_QUIET_HOURS):
    """Texting switched on through a stand-in Twilio."""
    use_config(monkeypatch, tmp_path, texting={"enabled": True, "quiet_hours": quiet})
    fake = FakeTwilio()
    monkeypatch.setattr(twilio.TwilioClient, "from_env", lambda *a, **k: fake)
    return fake


def draft(who, body="Hello Pat.", **target):
    target = target or {"prospect_id": PERSON}
    r = who.post("/api/texts", json={**target, "body": body})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def text_row(db, text_id):
    return one(db, "SELECT * FROM texts WHERE id = ?", (text_id,))


def opt_out_of_email(db, pid=PERSON):
    """They answered an email with "unsubscribe": the opt-out the Handler records."""
    execute(db, "UPDATE prospects SET status = 'opted_out' WHERE id = ?", (pid,))


# ── Drafting: POST /api/texts ──


def test_a_drafted_text_is_stored_waiting_with_who_drafted_it(db, client, agent):
    add_yes(db)
    mine = draft(client, "  Hi Pat,\n  9:30 Saturday works. ")
    theirs = draft(agent, "See you then.")
    stored = {r["id"]: r for r in rows(db, "SELECT * FROM texts")}
    assert set(stored) == {mine, theirs}
    assert {
        k: stored[mine][k]
        for k in ("prospect_id", "phone", "direction", "body", "status", "drafted_by", "sent_at")
    } == {
        "prospect_id": PERSON,
        "phone": PHONE,
        "direction": "out",
        "body": "Hi Pat, 9:30 Saturday works.",  # one line, as a text reads
        "status": "pending_review",
        "drafted_by": "you",
        "sent_at": None,
    }
    assert (stored[theirs]["status"], stored[theirs]["drafted_by"]) == ("pending_review", "agent")
    assert [(a, who, d["text_id"], d["by"]) for a, who, d in actions(db, "text_drafted")] == [
        ("text_drafted", "user", mine, "you"),
        ("text_drafted", "agent", theirs, "agent"),
    ]


def test_without_a_stored_yes_to_texts_no_text_is_drafted(db, client, agent):
    def refused(who, **target):
        r = who.post("/api/texts", json={**target, "body": "Hello"})
        assert r.status_code == 409, r.text
        return r.json()["code"]

    for who in (client, agent):
        assert refused(who, prospect_id=PERSON) == "no_consent"
        assert refused(who, phone=OTHER_PHONE) == "no_consent"
    add_yes(db, channel="call")  # a yes to calls is not a yes to texts
    assert refused(agent, prospect_id=PERSON) == "no_consent"
    add_yes(db)
    run(
        state_of(db).add_consent(
            phone=PHONE, channel="sms", status="revoked", evidence="Asked us to stop texting"
        )
    )
    assert refused(agent, prospect_id=PERSON) == "no_consent"  # the newest record wins
    assert count(db, "texts") == 0 and actions(db, "text_drafted") == []


def test_an_empty_long_unknown_or_blocked_text_is_refused_and_leaves_no_row(db, client, agent):
    add_yes(db)
    add_person(db, "p2", first_name="Lee", email="lee@example.com", phone="")
    for body, target in (
        ("   ", {"prospect_id": PERSON}),
        ("x" * 641, {"prospect_id": PERSON}),  # four segments at most
        ("Hello", {"prospect_id": "no-such-person"}),
        ("Hello", {"prospect_id": "p2"}),  # no number for them
        ("Hello", {"phone": "call me"}),
        ("Hello", {}),
    ):
        for who in (client, agent):
            r = who.post("/api/texts", json={**target, "body": body})
            assert r.status_code == 409 and r.json()["success"] is False, (body[:5], target)
    run(state_of(db).block_phone(PHONE, reason="manual", source="you"))
    r = agent.post("/api/texts", json={"prospect_id": PERSON, "body": "Hello"})
    assert r.status_code == 409 and r.json()["code"] == "do_not_contact"
    assert count(db, "texts") == 0


def test_someone_who_opted_out_of_email_gets_no_text_drafted_even_by_their_number(
    db, client, agent
):
    """docs/texting.md: "Someone who opted out of email is not texted or
    called." The check finds the person by number (POST /api/consent/check
    does); a draft that names only the number must be refused the same way."""
    add_yes(db)
    opt_out_of_email(db)
    by_person = agent.post("/api/texts", json={"prospect_id": PERSON, "body": "Hello"})
    assert by_person.status_code == 409 and by_person.json()["code"] == "opted_out"
    asked = agent.post("/api/consent/check", json={"channel": "sms", "phone": PHONE_AS_TYPED})
    assert asked.json()["code"] == "opted_out"
    by_number = agent.post("/api/texts", json={"phone": PHONE_AS_TYPED, "body": "Hello"})
    assert by_number.status_code == 409, by_number.text
    assert by_number.json()["code"] == "opted_out"
    assert count(db, "texts") == 0


# ── Approving and rejecting: POST /api/texts/{id}/approve and /reject ──


def test_approving_moves_one_waiting_text_once_and_logs_that_you_did(db, client):
    add_yes(db)
    text_id = draft(client)
    approved = client.post(f"/api/texts/{text_id}/approve")
    assert approved.status_code == 200, approved.text
    # Texting is off in a fresh config: approved, queued, nothing sent.
    assert approved.json() == {
        "success": True,
        "status": "approved",
        "note": "",
        "report": {"sent": 0, "blocked": 0, "waiting": 0, "failed": 0},
    }
    row = text_row(db, text_id)
    assert (row["status"], row["error"], row["sent_at"]) == ("approved", "", None)
    assert actions(db, "text_approved") == [("text_approved", "user", {"text_id": text_id})]
    assert client.post(f"/api/texts/{text_id}/approve").status_code == 409  # once
    assert client.post("/api/texts/no-such-text/approve").status_code == 409
    assert len(actions(db, "text_approved")) == 1 and text_row(db, text_id)["status"] == "approved"


def test_a_text_they_sent_you_can_be_neither_approved_nor_rejected(db, client):
    inbound = run(
        state_of(db).add_text(
            phone=PHONE, direction="in", body="Can you come Friday?", status="received"
        )
    )
    for action in ("approve", "reject"):
        assert client.post(f"/api/texts/{inbound}/{action}").status_code == 409
    assert text_row(db, inbound)["status"] == "received"
    assert actions(db, "text_approved") == []


def test_the_agent_can_never_approve_or_reject_a_text(db, client, agent):
    add_yes(db)
    text_id = draft(agent)
    before = snapshot(db)
    assert agent.post(f"/api/texts/{text_id}/approve").status_code == 403
    assert agent.post(f"/api/texts/{text_id}/reject").status_code == 403
    assert snapshot(db) == before
    assert text_row(db, text_id)["status"] == "pending_review"
    assert agent_calls(db)[-2:] == [
        ("POST", f"/api/texts/{text_id}/approve", 403),
        ("POST", f"/api/texts/{text_id}/reject", 403),
    ]


def test_an_approved_text_is_sent_once_through_your_twilio_when_the_check_allows(
    db, client, monkeypatch, tmp_path
):
    fake = texting_on(monkeypatch, tmp_path)
    add_yes(db)
    text_id = draft(client, "9:30 Saturday works.")
    answer = client.post(f"/api/texts/{text_id}/approve").json()
    assert answer["status"] == "sent" and answer["report"]["sent"] == 1
    first = "9:30 Saturday works. Reply STOP to opt out."  # the first text says how to stop
    assert fake.sent == [(PHONE, first)]
    row = text_row(db, text_id)
    assert (row["status"], row["body"], row["provider_sid"], row["error"]) == (
        "sent",
        first,
        "SM1",
        "",
    )
    assert row["sent_at"]
    assert [(a, who) for a, who, _ in actions(db, "text_sent")] == [("text_sent", "sender")]
    assert client.post(f"/api/texts/{text_id}/approve").status_code == 409
    assert len(fake.sent) == 1  # never twice


def test_an_approved_text_waits_out_their_quiet_hours(db, client, monkeypatch, tmp_path):
    now = datetime.now(UTC)
    around_now = {
        "start": (now - timedelta(hours=1)).strftime("%H:%M"),
        "end": (now + timedelta(hours=1)).strftime("%H:%M"),
    }
    fake = texting_on(monkeypatch, tmp_path, quiet=around_now)
    execute(db, "UPDATE prospects SET timezone = 'UTC' WHERE id = ?", (PERSON,))
    add_yes(db)
    text_id = draft(client)  # drafting is allowed: quiet hours are judged when it sends
    answer = client.post(f"/api/texts/{text_id}/approve").json()
    assert answer["status"] == "approved" and answer["report"]["waiting"] == 1
    assert "quiet hours" in answer["note"]
    row = text_row(db, text_id)
    assert row["status"] == "approved" and "quiet hours" in row["error"] and row["sent_at"] is None
    assert fake.sent == []


def test_a_text_to_someone_who_opted_out_of_email_since_it_was_drafted_is_held(
    db, client, monkeypatch, tmp_path
):
    fake = texting_on(monkeypatch, tmp_path)
    add_yes(db)
    text_id = draft(client)
    opt_out_of_email(db)
    answer = client.post(f"/api/texts/{text_id}/approve").json()
    assert answer["status"] == "blocked" and "opted out" in answer["note"]
    row = text_row(db, text_id)
    assert row["status"] == "blocked" and row["sent_at"] is None and fake.sent == []
    assert [(a, d["code"]) for a, _, d in actions(db, "text_blocked")] == [
        ("text_blocked", "opted_out")
    ]


def test_a_text_queued_by_number_is_held_when_they_have_since_opted_out_of_email(
    db, client, agent, monkeypatch, tmp_path
):
    """The same rule at the moment of sending: the check runs then, and it has
    to find the person behind a number that is in People."""
    fake = texting_on(monkeypatch, tmp_path)
    add_yes(db)
    text_id = draft(agent, phone=PHONE_AS_TYPED)
    opt_out_of_email(db)
    answer = client.post(f"/api/texts/{text_id}/approve").json()
    assert fake.sent == [], "texted someone who opted out of email"
    assert answer["status"] == "blocked"
    assert text_row(db, text_id)["status"] == "blocked"


def test_rejecting_works_while_a_text_waits_or_is_approved_and_never_after(
    db, client, monkeypatch, tmp_path
):
    add_yes(db)
    waiting, approved, sent, cancelled = (draft(client, f"Text {n}") for n in range(4))
    assert client.post(f"/api/texts/{approved}/approve").json()["status"] == "approved"
    execute(db, "UPDATE texts SET status = 'sent' WHERE id = ?", (sent,))
    execute(db, "UPDATE texts SET status = 'cancelled' WHERE id = ?", (cancelled,))
    for text_id in (waiting, approved):
        assert client.post(f"/api/texts/{text_id}/reject").json() == {"success": True}
        assert text_row(db, text_id)["status"] == "rejected"
    for text_id, status in ((sent, "sent"), (cancelled, "cancelled"), (waiting, "rejected")):
        assert client.post(f"/api/texts/{text_id}/reject").status_code == 409
        assert text_row(db, text_id)["status"] == status
    assert client.post("/api/texts/no-such-text/reject").status_code == 409
    # A rejected text never goes out: the next approval sends only its own
    # text (with no STOP line, since a text already went to this number).
    fake = texting_on(monkeypatch, tmp_path)
    fresh = draft(client, "Fresh one.")
    client.post(f"/api/texts/{fresh}/approve")
    assert fake.sent == [(PHONE, "Fresh one.")]
    assert [text_row(db, t)["status"] for t in (waiting, approved)] == ["rejected", "rejected"]


# ── A yes or a no: POST /api/consent ──

EVIDENCE = "Ticked the texts box on the quote form"


def test_a_yes_is_one_record_for_one_person_and_channel_made_by_you(db, client):
    r = client.post(
        "/api/consent",
        json={"phone": "303.555.0142", "channel": "sms", "source": "form", "evidence": EVIDENCE},
    )
    assert r.json() == {"success": True, "phone": PHONE, "channel": "sms", "status": "granted"}
    recorded = rows(db, "SELECT * FROM consents")
    assert [
        {k: c[k] for k in ("phone", "channel", "status", "prospect_id", "source", "evidence")}
        for c in recorded
    ] == [
        {
            "phone": PHONE,
            "channel": "sms",
            "status": "granted",
            "prospect_id": PERSON,  # found by their number
            "source": "form",
            "evidence": EVIDENCE,
        }
    ]
    assert recorded[0]["recorded_by"] == "you" and recorded[0]["created_at"]
    assert actions(db, "consent_recorded") == [
        ("consent_recorded", "user", {"prospect_id": PERSON, "channel": "sms", "status": "granted"})
    ]
    # A yes to texts is not a yes to calls.
    calls = client.post("/api/consent/check", json={"channel": "call", "prospect_id": PERSON})
    assert calls.json()["code"] == "no_consent"


@pytest.mark.parametrize(
    "body",
    [
        {"prospect_id": PERSON, "channel": "sms"},  # a yes with no evidence
        {"prospect_id": PERSON, "channel": "sms", "evidence": "   yes    "},
        {"prospect_id": PERSON, "channel": "email", "evidence": EVIDENCE},
        {"prospect_id": PERSON, "status": "maybe", "evidence": EVIDENCE},
        {"phone": "555-0142", "evidence": EVIDENCE},  # not a whole number
        {"prospect_id": "no-such-person", "evidence": EVIDENCE},
        {"evidence": EVIDENCE},
        # One person at a time: a list is no number.
        {"phone": [PHONE, OTHER_PHONE], "evidence": EVIDENCE},
        {"prospect_id": [PERSON, "p2"], "evidence": EVIDENCE},
    ],
)
def test_a_yes_without_evidence_a_real_number_or_one_person_is_refused(db, client, body):
    r = client.post("/api/consent", json=body)
    assert r.status_code == 400 and r.json()["success"] is False
    assert count(db, "consents") == 0 and actions(db, "consent_recorded") == []


def test_no_yes_can_be_recorded_for_a_number_that_replied_stop(db, client):
    run(state_of(db).block_phone(PHONE, reason="opted_out", source="reply STOP"))
    refused = client.post("/api/consent", json={"prospect_id": PERSON, "evidence": EVIDENCE})
    assert refused.status_code == 409 and "STOP" in refused.json()["message"]
    assert count(db, "consents") == 0
    # A no is still recorded.
    assert client.post("/api/consent", json={"prospect_id": PERSON, "status": "revoked"}).is_success
    assert [c["status"] for c in rows(db, "SELECT status FROM consents")] == ["revoked"]


def test_taking_a_yes_back_adds_a_record_and_cancels_what_was_queued(db, client):
    add_yes(db)
    waiting, approved = draft(client, "One"), draft(client, "Two")
    client.post(f"/api/texts/{approved}/approve")
    r = client.post("/api/consent", json={"prospect_id": PERSON, "status": "revoked"})
    assert r.json()["status"] == "revoked"
    # The yes is evidence: it stays as it was, and the newest record is the answer.
    assert [
        (c["status"], c["evidence"])
        for c in rows(db, "SELECT status, evidence FROM consents ORDER BY created_at, rowid")
    ] == [("granted", "Ticked the texts box on the quote form"), ("revoked", "")]
    for text_id in (waiting, approved):
        assert (text_row(db, text_id)["status"], text_row(db, text_id)["error"]) == (
            "cancelled",
            "consent taken back",
        )
    assert actions(db, "consent_recorded")[-1][2]["status"] == "revoked"
    assert client.post("/api/texts", json={"prospect_id": PERSON, "body": "Hi"}).status_code == 409


def test_the_agent_can_neither_record_nor_take_back_a_yes(db, client, agent):
    add_yes(db)
    queued = draft(agent)
    before = snapshot(db)
    for body in (
        {"prospect_id": "p1", "channel": "call", "evidence": "They said yes on the phone"},
        {"prospect_id": "p1", "status": "revoked"},
    ):
        r = agent.post("/api/consent", json=body)
        assert r.status_code == 403 and r.json()["error"] == "user_only"
    assert snapshot(db) == before
    assert text_row(db, queued)["status"] == "pending_review"
    assert agent_calls(db)[-2:] == [("POST", "/api/consent", 403)] * 2


# ── The check: POST /api/consent/check ──


def test_asking_the_check_answers_and_writes_nothing(db, client, agent):
    add_yes(db)
    add_person(db, "p2", first_name="Lee", email="lee@example.com", phone="720 555 0199")
    run(state_of(db).block_phone(OTHER_PHONE, reason="manual", source="you"))
    before = snapshot(db)
    answers = {
        (who, str(body)): who.post("/api/consent/check", json=body).json()
        for who in (client, agent)
        for body in (
            {"channel": "sms", "prospect_id": PERSON},
            {"channel": "sms", "phone": PHONE_AS_TYPED},
            {"channel": "call", "prospect_id": PERSON},
            {"channel": "fax", "prospect_id": PERSON},
            {"channel": "sms", "phone": "call me"},
            {"channel": "sms", "prospect_id": "p2"},
        )
    }
    codes = [a["code"] for a in answers.values()]
    assert codes == ["", "", "no_consent", "bad_channel", "no_number", "do_not_contact"] * 2
    assert [a["phone"] for a in answers.values()][:2] == [PHONE, PHONE]
    assert snapshot(db) == before


# ── The do-not-contact list: POST /api/phone-blocks and /remove ──


def test_blocking_a_number_records_it_and_cancels_only_its_queued_texts(db, client):
    add_yes(db)
    add_yes(db, phone=OTHER_PHONE, prospect_id="")
    waiting, approved = draft(client, "One"), draft(client, "Two")
    client.post(f"/api/texts/{approved}/approve")
    sent = draft(client, "Three")
    execute(db, "UPDATE texts SET status = 'sent' WHERE id = ?", (sent,))
    elsewhere = draft(client, "Other", phone=OTHER_PHONE)
    r = client.post("/api/phone-blocks", json={"phone": "303-555-0142"})
    assert r.json() == {"success": True, "phone": PHONE, "cancelled": 2}
    assert [
        (b["phone"], b["reason"], b["source"]) for b in rows(db, "SELECT * FROM phone_blocks")
    ] == [(PHONE, "manual", "you")]
    statuses = {
        t: (text_row(db, t)["status"], text_row(db, t)["error"])
        for t in (waiting, approved, sent, elsewhere)
    }
    assert statuses == {
        waiting: ("cancelled", "on your do-not-contact list"),
        approved: ("cancelled", "on your do-not-contact list"),
        sent: ("sent", ""),
        elsewhere: ("pending_review", ""),
    }
    check = client.post("/api/consent/check", json={"channel": "sms", "prospect_id": PERSON})
    assert check.json()["code"] == "do_not_contact"
    # Blocking again changes nothing.
    assert client.post("/api/phone-blocks", json={"prospect_id": PERSON}).json()["cancelled"] == 0
    assert count(db, "phone_blocks") == 1


def test_the_agent_may_block_a_number_and_the_block_says_so(db, agent):
    r = agent.post("/api/phone-blocks", json={"prospect_id": PERSON})
    assert r.json()["success"] is True
    assert one(db, "SELECT phone, reason, source FROM phone_blocks") == {
        "phone": PHONE,
        "reason": "manual",
        "source": "agent",
    }


def test_blocking_needs_a_real_number(db, client, agent):
    for who in (client, agent):
        for body in ({"phone": "nope"}, {"prospect_id": "no-such-person"}, {}):
            assert who.post("/api/phone-blocks", json=body).status_code == 400
    assert count(db, "phone_blocks") == 0


def test_a_stop_stays_a_stop_whoever_blocks_or_unblocks_the_number(db, client, agent):
    run(state_of(db).block_phone(PHONE, reason="opted_out", source="reply STOP"))
    for who in (client, agent):
        assert who.post("/api/phone-blocks", json={"phone": PHONE}).json()["success"]
    # Blocking by hand never turns their STOP into a block you could take off.
    assert one(db, "SELECT reason, source FROM phone_blocks") == {
        "reason": "opted_out",
        "source": "reply STOP",
    }
    refused = client.post("/api/phone-blocks/remove", json={"phone": PHONE})
    assert refused.status_code == 409
    assert count(db, "phone_blocks", "phone = ? AND reason = 'opted_out'", (PHONE,)) == 1


def test_only_you_take_a_number_you_added_off_the_list(db, client, agent):
    add_yes(db)
    client.post("/api/phone-blocks", json={"phone": PHONE})
    assert agent.post("/api/phone-blocks/remove", json={"phone": PHONE}).status_code == 403
    assert count(db, "phone_blocks") == 1
    for body in ({"phone": OTHER_PHONE}, {"phone": "nope"}, {}):
        assert client.post("/api/phone-blocks/remove", json=body).status_code == 409
    assert count(db, "phone_blocks") == 1
    r = client.post("/api/phone-blocks/remove", json={"phone": PHONE_AS_TYPED})
    assert r.json() == {"success": True, "phone": PHONE}
    assert count(db, "phone_blocks") == 0
    check = client.post("/api/consent/check", json={"channel": "sms", "prospect_id": PERSON})
    assert check.json()["allowed"] is True


# ── What the Texts and Texting screens read: GET /api/texting ──


def test_the_texting_screen_reads_the_queue_the_records_and_no_secret(
    db, client, agent, monkeypatch, tmp_path
):
    add_yes(db)
    first, second = draft(client, "First"), draft(agent, "Second")
    client.post(f"/api/texts/{second}/reject")
    third = draft(client, "Third")
    client.post("/api/phone-blocks", json={"phone": OTHER_PHONE})
    use_config(monkeypatch, tmp_path, texting={"enabled": True})
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "made-up-auth-token-for-tests")
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "+13035550100")
    for who in (client, agent):
        r = who.get("/api/texting")
        data = r.json()
        assert "made-up-auth-token-for-tests" not in r.text and "AC0000" not in r.text
        assert data["enabled"] is True and data["connected"] is True
        assert data["from"] == "+13035550100"
        assert [t["id"] for t in data["pending"]] == [first, third]  # oldest first
        assert {t["id"]: t["status"] for t in data["texts"]} == {
            first: "pending_review",
            second: "rejected",
            third: "pending_review",
        }
        assert [(c["phone"], c["first_name"]) for c in data["consents"]] == [(PHONE, "Pat")]
        assert [b["phone"] for b in data["blocked"]] == [OTHER_PHONE]
    assert count(db, "texts") == 3  # reading changed nothing
