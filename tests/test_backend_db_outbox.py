"""Database layer: the outbox (queue, edit, approve, reject, cancel, restore),
company stops and the suppression list.

Each test calls one write, then reads the rows back with plain sqlite3 and
checks the exact columns it wrote and that every other row is untouched.
Data is invented (example.com, .example).
"""

import json
from datetime import timedelta

import pytest

from sellbird.state import (
    AUTOPILOT_OFF_REASON,
    COLLEAGUE_REPLIED,
    COMPANY_STOP_KEY,
    HELD_FOR_REVIEW,
    MEETING_BOOKED,
    STALE_SENDING_ERROR,
)
from tests.helpers.backend_db import (
    FROZEN,
    FROZEN_ISO,
    LONG_AGO,
    add_company_row,
    add_outbox_row,
    add_prospect_row,
    assert_stamped_between,
    freeze_clock,
    utcnow,
)
from tests.helpers.db import count, insert, one, rows, snapshot, table

pytestmark = pytest.mark.asyncio


def _outbox(db_path: str, oid: str) -> dict:
    return one(db_path, "SELECT * FROM outbox WHERE id = ?", (oid,))


# ── add_outbox_item ──


async def test_add_outbox_item_writes_every_column(state):
    before = utcnow()
    item_id = await state.add_outbox_item(
        prospect_id="p1",
        to_email="  Pat@Example.COM ",
        subject="A question",
        body="Short body.",
        send_at="2026-12-14T09:00:00",
        status="approved",
        campaign_id="camp1",
        conversation_id="conv1",
        step=2,
        kind="sequence",
        provider="gmail",
        thread_ref="thread-1",
        in_reply_to="<m1@mail.example>",
        approved_by="autopilot",
        mailbox_id="mb1",
    )

    row = _outbox(state.db_path, item_id)
    assert_stamped_between(row.pop("created_at"), before, utcnow())
    assert_stamped_between(row.pop("updated_at"), before, utcnow())
    assert row == {
        "id": item_id,
        "campaign_id": "camp1",
        "prospect_id": "p1",
        "conversation_id": "conv1",
        "step": 2,
        "kind": "sequence",
        "to_email": "pat@example.com",
        "subject": "A question",
        "body": "Short body.",
        "status": "approved",
        "send_at": "2026-12-14T09:00:00",
        "sent_at": None,
        "provider": "gmail",
        "message_id": "",
        "thread_ref": "thread-1",
        "in_reply_to": "<m1@mail.example>",
        "error": "",
        "approved_by": "autopilot",
        "mailbox_id": "mb1",
    }


async def test_add_outbox_item_defaults_wait_for_review_from_the_main_mailbox(state):
    item_id = await state.add_outbox_item(
        prospect_id="p1", to_email="pat@example.com", subject="s", body="b", send_at=""
    )

    row = _outbox(state.db_path, item_id)
    assert {k: row[k] for k in ("status", "approved_by", "mailbox_id", "kind", "step")} == {
        "status": "pending_review",
        "approved_by": "",
        "mailbox_id": "",
        "kind": "sequence",
        "step": 1,
    }


async def test_add_outbox_item_same_campaign_slot_is_refused(state):
    first = await state.add_outbox_item(
        prospect_id="p1",
        to_email="pat@example.com",
        subject="first",
        body="b",
        send_at="2026-12-14T09:00:00",
        campaign_id="camp1",
        step=1,
    )
    before = table(state.db_path, "outbox")

    again = await state.add_outbox_item(
        prospect_id="p1",
        to_email="pat@example.com",
        subject="second",
        body="other",
        send_at="2026-12-15T09:00:00",
        campaign_id="camp1",
        step=1,
        approved_by="autopilot",
    )

    assert first is not None and again is None
    assert table(state.db_path, "outbox") == before


@pytest.mark.parametrize(
    ("campaign_id", "kind"),
    [("camp1", "reply"), ("", "sequence")],
    ids=["replies-are-not-slots", "no-campaign-is-not-a-slot"],
)
async def test_add_outbox_item_outside_a_campaign_slot_is_never_deduped(state, campaign_id, kind):
    for subject in ("one", "two"):
        await state.add_outbox_item(
            prospect_id="p1",
            to_email="pat@example.com",
            subject=subject,
            body="b",
            send_at="",
            campaign_id=campaign_id,
            step=1,
            kind=kind,
        )

    assert [r["subject"] for r in table(state.db_path, "outbox")] == ["one", "two"]


# ── update_outbox_item, edit_outbox_draft ──


async def test_update_outbox_item_writes_only_known_columns(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_outbox_row(state.db_path, "o1", "p1")
    add_outbox_row(state.db_path, "o2", "p2")
    other = _outbox(state.db_path, "o2")

    await state.update_outbox_item(
        "o1",
        status="sent",
        sent_at="2026-12-13T09:00:00",
        message_id="<sent@mail.example>",
        to_email="someone-else@example.com",  # not a column update may touch
        approved_by="you",
    )

    row = _outbox(state.db_path, "o1")
    assert {k: row[k] for k in ("status", "sent_at", "message_id", "updated_at")} == {
        "status": "sent",
        "sent_at": "2026-12-13T09:00:00",
        "message_id": "<sent@mail.example>",
        "updated_at": FROZEN_ISO,
    }
    assert row["to_email"] == "p1@example.com" and row["approved_by"] == ""
    assert _outbox(state.db_path, "o2") == other


async def test_update_outbox_item_with_nothing_allowed_writes_nothing(state):
    add_outbox_row(state.db_path, "o1", "p1")
    before = table(state.db_path, "outbox")

    await state.update_outbox_item("o1", to_email="x@example.com", prospect_id="p9")

    assert table(state.db_path, "outbox") == before


async def test_edit_outbox_draft_only_while_it_waits_for_review(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_outbox_row(state.db_path, "o1", "p1")
    add_outbox_row(state.db_path, "o2", "p2", status="approved")

    assert await state.edit_outbox_draft("o1", "New subject", "New body") == 1
    assert await state.edit_outbox_draft("o2", "Sneaky", "Sneaky") == 0
    assert await state.edit_outbox_draft("missing", "x", "y") == 0

    got = rows(
        state.db_path, "SELECT id, subject, body, status, updated_at FROM outbox ORDER BY id"
    )
    assert got == [
        {
            "id": "o1",
            "subject": "New subject",
            "body": "New body",
            "status": "pending_review",
            "updated_at": FROZEN_ISO,
        },
        {
            "id": "o2",
            "subject": "Hello",
            "body": "A short note.",
            "status": "approved",
            "updated_at": LONG_AGO,
        },
    ]


# ── restore_hand_cancelled_outbox ──


async def test_restore_hand_cancelled_outbox_reschedules_from_now_keeping_gaps(state, monkeypatch):
    freeze_clock(monkeypatch)
    reason = "sent_by_hand"
    add_outbox_row(
        state.db_path,
        "o1",
        "p1",
        status="cancelled",
        error=reason,
        step=1,
        send_at="2026-01-10T09:00:00",
        approved_by="you",
    )
    add_outbox_row(
        state.db_path,
        "o2",
        "p1",
        status="cancelled",
        error=reason,
        step=2,
        send_at="2026-01-13T09:00:00",
    )
    add_outbox_row(state.db_path, "o3", "p1", status="cancelled", error="bounced", step=3)
    add_outbox_row(state.db_path, "o4", "p2", status="cancelled", error=reason)
    untouched = snapshot(state.db_path, "outbox")["outbox"][2:]

    assert await state.restore_hand_cancelled_outbox("p1", reason) == 2

    got = rows(
        state.db_path,
        "SELECT id, status, error, send_at, updated_at FROM outbox WHERE id IN ('o1', 'o2') "
        "ORDER BY id",
    )
    assert got == [
        {
            "id": "o1",
            "status": "pending_review",
            "error": "",
            "send_at": FROZEN_ISO,
            "updated_at": FROZEN_ISO,
        },
        {
            "id": "o2",
            "status": "pending_review",
            "error": "",
            "send_at": (FROZEN + timedelta(days=3)).isoformat(),
            "updated_at": FROZEN_ISO,
        },
    ]
    assert table(state.db_path, "outbox")[2:] == untouched


async def test_restore_hand_cancelled_outbox_unreadable_send_at_goes_from_now(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_outbox_row(
        state.db_path, "o1", "p1", status="cancelled", error="sent_by_hand", send_at="not a time"
    )

    assert await state.restore_hand_cancelled_outbox("p1", "sent_by_hand") == 1

    assert one(state.db_path, "SELECT status, send_at FROM outbox") == {
        "status": "pending_review",
        "send_at": FROZEN_ISO,
    }


async def test_restore_hand_cancelled_outbox_with_nothing_to_restore(state):
    add_outbox_row(state.db_path, "o1", "p1", status="cancelled", error="bounced")
    before = table(state.db_path, "outbox")

    assert await state.restore_hand_cancelled_outbox("p1", "sent_by_hand") == 0

    assert table(state.db_path, "outbox") == before


# ── reject, approve, requeue ──


async def test_reject_outbox_item_keeps_an_unrelated_error(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_outbox_row(state.db_path, "o1", "p1", error="Quota reached; try tomorrow")
    add_outbox_row(state.db_path, "o2", "p2", status="sent")

    assert await state.reject_outbox_item("o1") == 1
    assert await state.reject_outbox_item("o2") == 0

    got = rows(state.db_path, "SELECT id, status, error, updated_at FROM outbox ORDER BY id")
    assert got == [
        {
            "id": "o1",
            "status": "rejected",
            "error": "Quota reached; try tomorrow",
            "updated_at": FROZEN_ISO,
        },
        {"id": "o2", "status": "sent", "error": "", "updated_at": LONG_AGO},
    ]


async def test_approve_outbox_one_item(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_outbox_row(state.db_path, "o1", "p1", error=HELD_FOR_REVIEW + "a link to elsewhere")
    add_outbox_row(state.db_path, "o2", "p2")
    other = _outbox(state.db_path, "o2")

    assert await state.approve_outbox("o1") == 1

    row = _outbox(state.db_path, "o1")
    assert {k: row[k] for k in ("status", "approved_by", "error", "updated_at")} == {
        "status": "approved",
        "approved_by": "you",
        "error": "",
        "updated_at": FROZEN_ISO,
    }
    assert _outbox(state.db_path, "o2") == other


async def test_approve_all_skips_held_items_and_anything_not_pending(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_outbox_row(state.db_path, "o1", "p1", error="Precleared: a note")
    add_outbox_row(state.db_path, "o2", "p2")
    add_outbox_row(state.db_path, "o3", "p3", error=HELD_FOR_REVIEW + "quotes instructions")
    add_outbox_row(state.db_path, "o4", "p4", status="rejected")
    add_outbox_row(state.db_path, "o5", "p5", status="sent")
    untouched = table(state.db_path, "outbox")[2:]

    assert await state.approve_outbox() == 2

    got = rows(
        state.db_path,
        "SELECT id, status, approved_by, error, updated_at FROM outbox WHERE id IN ('o1', 'o2') "
        "ORDER BY id",
    )
    assert got == [
        {"id": i, "status": "approved", "approved_by": "you", "error": "", "updated_at": FROZEN_ISO}
        for i in ("o1", "o2")
    ]
    assert table(state.db_path, "outbox")[2:] == untouched


async def test_requeue_autopilot_approved_returns_only_unsent_autopilot_mail(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_outbox_row(state.db_path, "o1", "p1", status="approved", approved_by="autopilot")
    add_outbox_row(state.db_path, "o2", "p2", status="approved", approved_by="earlier")
    add_outbox_row(state.db_path, "o3", "p3", status="approved", approved_by="you")
    add_outbox_row(state.db_path, "o4", "p4", status="sending", approved_by="autopilot")
    add_outbox_row(state.db_path, "o5", "p5", status="sent", approved_by="autopilot")
    untouched = table(state.db_path, "outbox")[2:]

    assert await state.requeue_autopilot_approved() == 2

    got = rows(
        state.db_path,
        "SELECT id, status, approved_by, error, updated_at FROM outbox WHERE id IN ('o1', 'o2') "
        "ORDER BY id",
    )
    assert got == [
        {
            "id": i,
            "status": "pending_review",
            "approved_by": "",
            "error": AUTOPILOT_OFF_REASON,
            "updated_at": FROZEN_ISO,
        }
        for i in ("o1", "o2")
    ]
    assert table(state.db_path, "outbox")[2:] == untouched


# ── cancel_pending_outbox_for_prospect, stop_company ──


async def test_cancel_pending_outbox_for_prospect_cancels_only_unsent_mail(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_outbox_row(state.db_path, "o1", "p1", step=1)
    add_outbox_row(state.db_path, "o2", "p1", step=2, status="approved")
    add_outbox_row(state.db_path, "o3", "p1", step=3, status="sending")
    add_outbox_row(state.db_path, "o4", "p1", step=4, status="sent")
    add_outbox_row(state.db_path, "o5", "p2")
    untouched = table(state.db_path, "outbox")[2:]

    assert await state.cancel_pending_outbox_for_prospect("p1", reason=MEETING_BOOKED) == 2

    got = rows(
        state.db_path,
        "SELECT id, status, error, updated_at FROM outbox WHERE id IN ('o1', 'o2') ORDER BY id",
    )
    assert got == [
        {"id": i, "status": "cancelled", "error": MEETING_BOOKED, "updated_at": FROZEN_ISO}
        for i in ("o1", "o2")
    ]
    assert table(state.db_path, "outbox")[2:] == untouched


async def test_stop_company_marks_it_and_cancels_colleagues_sequence_mail(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_company_row(state.db_path, "co1", domain="plumbing.example")
    add_company_row(state.db_path, "co2", domain="drains.example")
    add_prospect_row(state.db_path, "pat", company_id="co1", email="pat@plumbing.example")
    add_prospect_row(state.db_path, "sam", company_id="co1", email="sam@plumbing.example")
    add_prospect_row(state.db_path, "lee", company_id="co2", email="lee@drains.example")
    add_outbox_row(state.db_path, "sam-seq", "sam")
    add_outbox_row(state.db_path, "sam-ok", "sam", step=2, status="approved")
    add_outbox_row(state.db_path, "sam-reply", "sam", kind="reply", campaign_id="")
    add_outbox_row(state.db_path, "pat-seq", "pat")
    add_outbox_row(state.db_path, "lee-seq", "lee")
    untouched = table(state.db_path, "outbox")[2:]

    assert await state.stop_company("pat") == 2

    assert one(state.db_path, "SELECT * FROM settings") == {
        "key": COMPANY_STOP_KEY + "pat",
        "value": "Pat Example",
        "updated_at": FROZEN_ISO,
    }
    got = rows(
        state.db_path,
        "SELECT id, status, error, updated_at FROM outbox WHERE prospect_id = 'sam' "
        "AND kind = 'sequence' ORDER BY id",
    )
    assert got == [
        {
            "id": i,
            "status": "cancelled",
            "error": f"{COLLEAGUE_REPLIED} (Pat Example)",
            "updated_at": FROZEN_ISO,
        }
        for i in ("sam-ok", "sam-seq")
    ]
    assert table(state.db_path, "outbox")[2:] == untouched


async def test_stop_company_names_them_by_address_when_there_is_no_name(state):
    add_prospect_row(state.db_path, "p1", first_name="", last_name="", email="info@shop.example")

    await state.stop_company("p1")

    assert one(state.db_path, "SELECT value FROM settings") == {"value": "info@shop.example"}


async def test_stop_company_for_nobody_writes_nothing(state):
    add_outbox_row(state.db_path, "o1", "p1")
    before = snapshot(state.db_path)

    assert await state.stop_company("missing") == 0

    assert snapshot(state.db_path) == before


# ── claim_outbox_item, fail_stale_sending_outbox: the edges test_outbox_claim.py leaves ──


async def test_claim_outbox_item_takes_only_approved_mail_that_is_due(state, monkeypatch):
    freeze_clock(monkeypatch)
    add_outbox_row(state.db_path, "due", "p1", status="approved", send_at=LONG_AGO)
    add_outbox_row(state.db_path, "unscheduled", "p2", status="approved", send_at=None)
    add_outbox_row(
        state.db_path,
        "later",
        "p3",
        status="approved",
        send_at=(FROZEN + timedelta(minutes=1)).isoformat(),
    )
    add_outbox_row(state.db_path, "draft", "p4", status="pending_review", send_at=LONG_AGO)
    untouched = table(state.db_path, "outbox")[2:]

    assert [await state.claim_outbox_item(i) for i in ("due", "unscheduled", "later", "draft")] == [
        True,
        True,
        False,
        False,
    ]

    got = rows(
        state.db_path,
        "SELECT id, status, updated_at FROM outbox WHERE id IN ('due', 'unscheduled') ORDER BY id",
    )
    assert got == [
        {"id": "due", "status": "sending", "updated_at": FROZEN_ISO},
        {"id": "unscheduled", "status": "sending", "updated_at": FROZEN_ISO},
    ]
    assert table(state.db_path, "outbox")[2:] == untouched


async def test_fail_stale_sending_outbox_touches_only_old_claims(state, monkeypatch):
    freeze_clock(monkeypatch)
    old = (FROZEN - timedelta(minutes=16)).isoformat()
    add_outbox_row(state.db_path, "stuck", "p1", status="sending", updated_at=old)
    add_outbox_row(
        state.db_path,
        "in-flight",
        "p2",
        status="sending",
        updated_at=(FROZEN - timedelta(minutes=5)).isoformat(),
    )
    add_outbox_row(state.db_path, "old-approved", "p3", status="approved", updated_at=old)
    untouched = table(state.db_path, "outbox")[1:]

    assert await state.fail_stale_sending_outbox() == 1

    assert one(
        state.db_path, "SELECT status, error, updated_at FROM outbox WHERE id = 'stuck'"
    ) == {
        "status": "failed",
        "error": STALE_SENDING_ERROR,
        "updated_at": FROZEN_ISO,
    }
    assert table(state.db_path, "outbox")[1:] == untouched


# ── Suppressions ──


async def test_add_suppression_writes_the_normalised_row(state):
    before = utcnow()
    assert await state.add_suppression(
        "domain", "https://www.Plumbing.EXAMPLE/contact", "complaint", source="s" * 250
    )

    row = one(state.db_path, "SELECT * FROM suppressions")
    assert_stamped_between(row.pop("created_at"), before, utcnow())
    assert len(row.pop("id")) == 32
    assert row == {
        "kind": "domain",
        "value": "plumbing.example",
        "reason": "complaint",
        "source": "s" * 200,
    }


async def test_add_suppression_unknown_reason_is_stored_as_manual(state):
    assert await state.add_suppression("address", " Pat@Example.com ", "because")

    assert one(state.db_path, "SELECT kind, value, reason FROM suppressions") == {
        "kind": "address",
        "value": "pat@example.com",
        "reason": "manual",
    }


async def test_add_suppression_twice_keeps_the_first(state):
    assert await state.add_suppression("address", "pat@example.com", "opted_out", "reply")
    before = table(state.db_path, "suppressions")

    assert await state.add_suppression("address", "PAT@example.com", "manual", "you") is False

    assert table(state.db_path, "suppressions") == before


@pytest.mark.parametrize(
    ("kind", "value"),
    [("phone", "pat@example.com"), ("address", "not-an-address"), ("domain", "localhost")],
)
async def test_add_suppression_refuses_bad_input_and_writes_nothing(state, kind, value):
    with pytest.raises(ValueError):
        await state.add_suppression(kind, value)

    assert count(state.db_path, "suppressions") == 0


async def test_remove_suppression_deletes_only_that_row(state):
    insert(state.db_path, "suppressions", id="s1", kind="address", value="a@example.com")
    insert(state.db_path, "suppressions", id="s2", kind="address", value="b@example.com")
    keep = table(state.db_path, "suppressions")[1:]

    assert await state.remove_suppression("s1") is True
    assert await state.remove_suppression("s1") is False

    assert table(state.db_path, "suppressions") == keep


# ── Reads with branches no other test reaches ──


async def test_count_outbox_sent_today_per_mailbox(state):
    today = utcnow().isoformat()
    add_outbox_row(state.db_path, "o1", "p1", status="sent", sent_at=today, mailbox_id="")
    add_outbox_row(state.db_path, "o2", "p2", status="sent", sent_at=today, mailbox_id="mb1")
    add_outbox_row(
        state.db_path, "o3", "p3", status="sent", sent_at=today, mailbox_id="mb1", kind="reply"
    )
    add_outbox_row(state.db_path, "o4", "p4", status="sent", sent_at=LONG_AGO, mailbox_id="mb1")

    assert await state.count_outbox_sent_today() == 3
    assert await state.count_outbox_sent_today(mailbox_id="") == 1
    assert await state.count_outbox_sent_today(mailbox_id="mb1") == 2
    assert await state.count_outbox_sent_today(kind="sequence", mailbox_id="mb1") == 1
    assert await state.count_outbox_sent_today(since=LONG_AGO, mailbox_id="mb1") == 3


async def test_get_step_delay_days_reads_the_plan_and_survives_a_bad_one(state):
    insert(
        state.db_path,
        "campaigns",
        id="c1",
        sequence_json=json.dumps(
            [{"step": 1}, {"step": 2, "delay_days": 4}, {"step": 3, "delay_days": -2}]
        ),
    )
    insert(state.db_path, "campaigns", id="c2", sequence_json="{broken")
    insert(state.db_path, "campaigns", id="c3", sequence_json='[{"step": "two"}]')

    assert await state.get_step_delay_days("c1", 2) == 4
    assert await state.get_step_delay_days("c1", 3) == 0
    assert await state.get_step_delay_days("c1", 9) is None
    assert await state.get_step_delay_days("c2", 1) is None
    assert await state.get_step_delay_days("c3", 2) is None
    assert await state.get_step_delay_days("missing", 1) is None


async def test_find_outbox_by_message_id_never_matches_a_blank_id(state):
    add_outbox_row(state.db_path, "o1", "p1", message_id="")
    add_outbox_row(state.db_path, "o2", "p2", message_id="<x@mail.example>")

    assert await state.find_outbox_by_message_id("") is None
    assert (await state.find_outbox_by_message_id("<x@mail.example>"))["id"] == "o2"
