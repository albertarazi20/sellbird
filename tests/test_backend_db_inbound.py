"""Database layer: consent, the phone do-not-contact list, texts, leads,
brand mentions and social drafts.

Each test calls one write and reads the rows back with plain sqlite3. Phone
numbers are from the fictional 555-01xx range; everything else is invented.
"""

import json

import pytest

from tests.helpers.backend_db import FROZEN_ISO, add_prospect_row, freeze_clock
from tests.helpers.db import count, insert, one, rows, snapshot, table

pytestmark = pytest.mark.asyncio

PHONE = "+13035550100"
OTHER_PHONE = "+13035550199"


# ── Consent ──


async def test_add_consent_writes_one_record_and_never_edits_an_earlier_one(state, monkeypatch):
    freeze_clock(monkeypatch)
    first = await state.add_consent(
        phone=PHONE,
        channel="sms",
        status="granted",
        prospect_id="p1",
        source="s" * 80,
        evidence="e" * 600,
        recorded_by="you",
    )
    earlier = table(state.db_path, "consents")

    second = await state.add_consent(phone=PHONE, channel="sms", status="revoked")

    got = table(state.db_path, "consents")
    assert (
        got[0]
        == earlier[0]
        == {
            "id": first,
            "prospect_id": "p1",
            "phone": PHONE,
            "channel": "sms",
            "status": "granted",
            "source": "s" * 60,
            "evidence": "e" * 500,
            "recorded_by": "you",
            "created_at": FROZEN_ISO,
        }
    )
    assert got[1] == {
        "id": second,
        "prospect_id": "",
        "phone": PHONE,
        "channel": "sms",
        "status": "revoked",
        "source": "",
        "evidence": "",
        "recorded_by": "you",
        "created_at": FROZEN_ISO,
    }


# ── Phone do-not-contact list ──


async def test_block_phone_writes_the_row(state, monkeypatch):
    freeze_clock(monkeypatch)

    await state.block_phone(PHONE, reason="manual", source="x" * 150)

    assert table(state.db_path, "phone_blocks") == [
        {"phone": PHONE, "reason": "manual", "source": "x" * 120, "created_at": FROZEN_ISO}
    ]


async def test_block_phone_twice_by_hand_keeps_the_first(state):
    await state.block_phone(PHONE, reason="manual", source="pat@example.com")
    before = table(state.db_path, "phone_blocks")

    await state.block_phone(PHONE, reason="manual", source="sam@example.com")

    assert table(state.db_path, "phone_blocks") == before


async def test_a_stop_reply_to_a_number_already_on_the_list_cannot_be_undone(state):
    """texting.py records a STOP with block_phone(reason="opted_out"). The
    number may already be on the list because the user added it by hand.
    docs/texting.md: a STOP puts the number on the list and "only the person
    can undo that"; unblock_phone: "One that said STOP stays"."""
    await state.block_phone(PHONE, reason="manual", source="you")
    await state.block_phone(PHONE, reason="opted_out", source="reply STOP")

    stored = one(state.db_path, "SELECT reason, source FROM phone_blocks")
    removed = await state.unblock_phone(PHONE)

    assert (stored, removed, count(state.db_path, "phone_blocks")) == (
        {"reason": "opted_out", "source": "reply STOP"},
        False,
        1,
    ), "the STOP was dropped, so taking the number off the list by hand removed it"


async def test_unblock_phone_removes_a_hand_added_number_only(state):
    await state.block_phone(PHONE, reason="manual")
    await state.block_phone(OTHER_PHONE, reason="opted_out", source="reply STOP")
    stop = table(state.db_path, "phone_blocks")[1:]

    assert await state.unblock_phone(PHONE) is True
    assert await state.unblock_phone(OTHER_PHONE) is False
    assert await state.unblock_phone("+13035550142") is False

    assert table(state.db_path, "phone_blocks") == stop


async def test_prospect_id_for_phone_matches_the_last_ten_digits(state):
    add_prospect_row(state.db_path, "p1", phone="(303) 555-0123")
    add_prospect_row(state.db_path, "p2", phone="")

    assert await state.prospect_id_for_phone("+1 303 555 0123") == "p1"
    assert await state.prospect_id_for_phone("+17205550123") == ""
    # Too few digits to be a number: never matched, even against a blank phone.
    assert await state.prospect_id_for_phone("12-34") == ""
    assert await state.prospect_id_for_phone("") == ""


# ── Texts ──


async def test_add_text_writes_every_column(state, monkeypatch):
    freeze_clock(monkeypatch)

    tid = await state.add_text(
        phone=PHONE,
        direction="out",
        body="Hi Pat",
        status="pending_review",
        prospect_id="p1",
        drafted_by="agent",
        provider_sid="",
    )
    inbound = await state.add_text(
        phone=PHONE,
        direction="in",
        body="Yes please",
        status="received",
        provider_sid="SM0001",
        created_at="2026-12-12T08:00:00",
    )

    assert table(state.db_path, "texts") == [
        {
            "id": tid,
            "prospect_id": "p1",
            "phone": PHONE,
            "direction": "out",
            "body": "Hi Pat",
            "status": "pending_review",
            "error": "",
            "provider_sid": "",
            "drafted_by": "agent",
            "created_at": FROZEN_ISO,
            "sent_at": None,
        },
        {
            "id": inbound,
            "prospect_id": "",
            "phone": PHONE,
            "direction": "in",
            "body": "Yes please",
            "status": "received",
            "error": "",
            "provider_sid": "SM0001",
            "drafted_by": "",
            "created_at": "2026-12-12T08:00:00",
            "sent_at": None,
        },
    ]


async def test_update_text_writes_only_allowed_columns(state):
    insert(state.db_path, "texts", id="t1", phone=PHONE, direction="out", body="Hi")
    insert(state.db_path, "texts", id="t2", phone=PHONE, direction="out", body="Other")
    other = table(state.db_path, "texts")[1]

    await state.update_text(
        "t1",
        status="sent",
        sent_at="2026-12-13T10:00:00",
        provider_sid="SM0002",
        phone=OTHER_PHONE,
        direction="in",
    )

    row = one(state.db_path, "SELECT * FROM texts WHERE id = 't1'")
    assert {k: row[k] for k in ("status", "sent_at", "provider_sid", "phone", "direction")} == {
        "status": "sent",
        "sent_at": "2026-12-13T10:00:00",
        "provider_sid": "SM0002",
        "phone": PHONE,
        "direction": "out",
    }
    assert table(state.db_path, "texts")[1] == other


async def test_update_text_with_nothing_allowed_writes_nothing(state):
    insert(state.db_path, "texts", id="t1", phone=PHONE, direction="out", body="Hi")
    before = table(state.db_path, "texts")

    await state.update_text("t1", phone=OTHER_PHONE)

    assert table(state.db_path, "texts") == before


async def test_set_text_status_moves_outbound_texts_only(state):
    insert(
        state.db_path,
        "texts",
        id="out1",
        phone=PHONE,
        direction="out",
        status="approved",
        error="quiet hours",
    )
    insert(state.db_path, "texts", id="in1", phone=PHONE, direction="in", status="approved")
    insert(state.db_path, "texts", id="out2", phone=PHONE, direction="out", status="sent")
    untouched = table(state.db_path, "texts")[1:]

    assert await state.set_text_status("out1", "sending", only_from=("approved",)) is True
    assert await state.set_text_status("in1", "sending", only_from=("approved",)) is False
    assert await state.set_text_status("out2", "sending", only_from=("approved",)) is False

    assert one(state.db_path, "SELECT status, error FROM texts WHERE id = 'out1'") == {
        "status": "sending",
        "error": "",
    }
    assert table(state.db_path, "texts")[1:] == untouched


async def test_cancel_texts_for_cancels_only_unsent_outbound_to_that_number(state):
    insert(state.db_path, "texts", id="a", phone=PHONE, direction="out", status="pending_review")
    insert(state.db_path, "texts", id="b", phone=PHONE, direction="out", status="approved")
    insert(state.db_path, "texts", id="c", phone=PHONE, direction="out", status="sent")
    insert(state.db_path, "texts", id="d", phone=PHONE, direction="in", status="received")
    insert(state.db_path, "texts", id="e", phone=OTHER_PHONE, direction="out", status="approved")
    untouched = table(state.db_path, "texts")[2:]

    assert await state.cancel_texts_for(PHONE, "they replied STOP") == 2

    got = rows(state.db_path, "SELECT id, status, error FROM texts WHERE id IN ('a', 'b')")
    assert got == [
        {"id": "a", "status": "cancelled", "error": "they replied STOP"},
        {"id": "b", "status": "cancelled", "error": "they replied STOP"},
    ]
    assert table(state.db_path, "texts")[2:] == untouched


# ── Leads ──


async def test_add_lead_writes_every_column_and_dedups_on_the_key(state, monkeypatch):
    freeze_clock(monkeypatch)

    lead_id = await state.add_lead(
        prospect_id="p1",
        source="form",
        via="forms@site.example",
        form_name="Quote",
        email=" Pat@Example.COM ",
        phone=PHONE,
        name="Pat Example",
        message="Need a quote",
        fields={"budget": "small"},
        note="first",
        mailbox_id="mb1",
        dedup_key="msg-1",
    )
    first = table(state.db_path, "leads")
    again = await state.add_lead(email="sam@example.com", dedup_key="msg-1")

    assert again is None
    assert (
        table(state.db_path, "leads")
        == first
        == [
            {
                "id": lead_id,
                "prospect_id": "p1",
                "source": "form",
                "via": "forms@site.example",
                "form_name": "Quote",
                "email": "pat@example.com",
                "phone": PHONE,
                "name": "Pat Example",
                "message": "Need a quote",
                "fields_json": '{"budget": "small"}',
                "status": "new",
                "note": "first",
                "outbox_id": "",
                "conversation_id": "",
                "mailbox_id": "mb1",
                "draft_tries": 0,
                "dedup_key": "msg-1",
                "created_at": FROZEN_ISO,
            }
        ]
    )


async def test_add_lead_without_a_key_is_never_deduped(state):
    await state.add_lead(email="pat@example.com")
    await state.add_lead(email="pat@example.com")

    assert count(state.db_path, "leads") == 2


async def test_update_lead_writes_only_allowed_columns(state):
    insert(state.db_path, "leads", id="l1", email="pat@example.com")
    insert(state.db_path, "leads", id="l2", email="sam@example.com")
    other = table(state.db_path, "leads")[1]

    await state.update_lead(
        "l1", status="answered", outbox_id="o1", draft_tries=2, email="x@example.com"
    )

    row = one(state.db_path, "SELECT * FROM leads WHERE id = 'l1'")
    assert {k: row[k] for k in ("status", "outbox_id", "draft_tries", "email")} == {
        "status": "answered",
        "outbox_id": "o1",
        "draft_tries": 2,
        "email": "pat@example.com",
    }
    assert table(state.db_path, "leads")[1] == other


async def test_update_lead_with_nothing_allowed_writes_nothing(state):
    insert(state.db_path, "leads", id="l1", email="pat@example.com")
    before = table(state.db_path, "leads")

    await state.update_lead("l1", email="x@example.com")

    assert table(state.db_path, "leads") == before


async def test_get_lead_survives_unreadable_fields(state):
    insert(state.db_path, "leads", id="l1", fields_json="{not json")

    assert (await state.get_lead("l1"))["fields"] == {}


# ── Mentions ──


async def test_add_mention_watch_writes_it_and_refuses_the_same_term_in_any_case(
    state, monkeypatch
):
    freeze_clock(monkeypatch)

    wid = await state.add_mention_watch("Example Plumbing", "brand", added_by="agent")
    before = table(state.db_path, "mention_watches")

    assert await state.add_mention_watch("EXAMPLE plumbing", "competitor") is None
    assert (
        table(state.db_path, "mention_watches")
        == before
        == [
            {
                "id": wid,
                "term": "Example Plumbing",
                "kind": "brand",
                "active": 1,
                "added_by": "agent",
                "created_at": FROZEN_ISO,
            }
        ]
    )


async def test_set_mention_watch_active_and_remove_keep_what_was_found(state):
    insert(state.db_path, "mention_watches", id="w1", term="Example Plumbing")
    insert(state.db_path, "mention_watches", id="w2", term="Example Drains")
    insert(
        state.db_path,
        "mentions",
        id="m1",
        watch_id="w1",
        source="news",
        url="https://news.example/1",
    )
    mentions = table(state.db_path, "mentions")

    assert await state.set_mention_watch_active("w1", False) is True
    assert one(state.db_path, "SELECT active FROM mention_watches WHERE id = 'w1'") == {"active": 0}
    assert await state.set_mention_watch_active("missing", True) is False

    assert await state.remove_mention_watch("w1") is True
    assert await state.remove_mention_watch("w1") is False

    assert [r["id"] for r in table(state.db_path, "mention_watches")] == ["w2"]
    assert table(state.db_path, "mentions") == mentions


async def test_add_mention_writes_every_column_and_refuses_the_same_address(state, monkeypatch):
    freeze_clock(monkeypatch)

    mid = await state.add_mention(
        watch_id="w1",
        term="Example Plumbing",
        watch_kind="brand",
        source="hackernews",
        url="https://news.example/item/1",
        title="A title",
        body="Some text",
        author="pat_example",
        posted_at="2026-12-12",
        hint="question",
    )
    before = table(state.db_path, "mentions")

    again = await state.add_mention(
        watch_id="w2",
        term="Other",
        watch_kind="competitor",
        source="news",
        url="https://news.example/item/1",
    )

    assert again is None
    assert (
        table(state.db_path, "mentions")
        == before
        == [
            {
                "id": mid,
                "watch_id": "w1",
                "term": "Example Plumbing",
                "watch_kind": "brand",
                "source": "hackernews",
                "url": "https://news.example/item/1",
                "title": "A title",
                "body": "Some text",
                "author": "pat_example",
                "posted_at": "2026-12-12",
                "hint": "question",
                "kind": "",
                "status": "new",
                "reply": "",
                "reply_by": "",
                "note": "",
                "prospect_id": "",
                "found_at": FROZEN_ISO,
            }
        ]
    )


async def test_update_mention_writes_only_allowed_columns(state):
    insert(state.db_path, "mentions", id="m1", source="news", url="https://news.example/1")
    insert(state.db_path, "mentions", id="m2", source="news", url="https://news.example/2")
    other = table(state.db_path, "mentions")[1]

    assert await state.update_mention(
        "m1", status="replied", reply="Thanks!", reply_by="you", url="https://elsewhere.example"
    )
    assert await state.update_mention("missing", status="replied") is False
    assert await state.update_mention("m1", url="https://elsewhere.example") is False

    row = one(state.db_path, "SELECT * FROM mentions WHERE id = 'm1'")
    assert {k: row[k] for k in ("status", "reply", "reply_by", "url")} == {
        "status": "replied",
        "reply": "Thanks!",
        "reply_by": "you",
        "url": "https://news.example/1",
    }
    assert table(state.db_path, "mentions")[1] == other


# ── Social playbooks and posts ──


async def test_set_social_playbook_inserts_then_updates_one_row(state, monkeypatch):
    freeze_clock(monkeypatch)

    await state.set_social_playbook("linkedin_founder", True)
    await state.set_social_playbook("instagram_trades", True)
    await state.set_social_playbook("linkedin_founder", False)

    assert table(state.db_path, "social_playbooks") == [
        {"key": "linkedin_founder", "active": 0, "updated_at": FROZEN_ISO},
        {"key": "instagram_trades", "active": 1, "updated_at": FROZEN_ISO},
    ]


async def test_add_social_post_writes_a_draft_waiting_for_review(state, monkeypatch):
    freeze_clock(monkeypatch)

    pid = await state.add_social_post(
        playbook="linkedin_founder",
        platform="linkedin",
        body="We fixed 40 leaks this month.",
        media_note="photo of a van",
        drafted_by="agent",
    )

    assert table(state.db_path, "social_posts") == [
        {
            "id": pid,
            "playbook": "linkedin_founder",
            "platform": "linkedin",
            "body": "We fixed 40 leaks this month.",
            "media_note": "photo of a van",
            "status": "pending_review",
            "drafted_by": "agent",
            "posted_url": "",
            "created_at": FROZEN_ISO,
            "approved_at": None,
            "posted_at": None,
        }
    ]


async def test_move_social_post_only_from_the_given_statuses(state):
    insert(state.db_path, "social_posts", id="s1", platform="linkedin", body="Draft")
    insert(
        state.db_path, "social_posts", id="s2", platform="linkedin", body="Done", status="posted"
    )
    other = table(state.db_path, "social_posts")[1]

    assert await state.move_social_post(
        "s1",
        "approved",
        only_from=("pending_review",),
        body="Edited",
        approved_at="2026-12-13T09:00:00",
        platform="x",
    )
    assert not await state.move_social_post("s2", "approved", only_from=("pending_review",))
    assert not await state.move_social_post("s1", "approved", only_from=("pending_review",))

    row = one(state.db_path, "SELECT * FROM social_posts WHERE id = 's1'")
    assert {k: row[k] for k in ("status", "body", "approved_at", "platform")} == {
        "status": "approved",
        "body": "Edited",
        "approved_at": "2026-12-13T09:00:00",
        "platform": "linkedin",
    }
    assert table(state.db_path, "social_posts")[1] == other


# ── Reads over these tables with branches no other test reaches ──


async def test_get_texts_for_prospect_ignores_lookalike_ids_and_broken_campaigns(state):
    insert(state.db_path, "outbox", id="o1", prospect_id="p1", body="Outbox body")
    insert(
        state.db_path,
        "campaigns",
        id="c1",
        prospect_ids_json='["p1"]',
        sequence_json=json.dumps([{"step": 1, "body": "Template for p1"}, "not a step"]),
    )
    # "p1" appears inside "p10": the LIKE pre-filter matches, the real check must not.
    insert(
        state.db_path,
        "campaigns",
        id="c2",
        prospect_ids_json='["p10"]',
        sequence_json='[{"step": 1, "body": "Someone else"}]',
    )
    insert(state.db_path, "campaigns", id="c3", prospect_ids_json='["p1"]', sequence_json="{bad")

    texts = await state.get_texts_for_prospect("p1")

    assert sorted(texts) == ["Outbox body", "Template for p1"]


async def test_person_record_survives_an_unreadable_thread(state):
    add_prospect_row(state.db_path, "p1", phone=PHONE)
    insert(state.db_path, "conversations", id="c1", prospect_id="p1", thread_json="{bad")
    insert(state.db_path, "conversations", id="c2", prospect_id="p1", thread_json='{"a": 1}')
    insert(state.db_path, "phone_blocks", phone=PHONE, reason="opted_out")
    before = snapshot(state.db_path)

    record = await state.person_record("p1")

    assert [c["thread"] for c in record["conversations"]] == [[], []]
    assert record["phone_blocked"] == "opted_out"
    assert await state.person_record("missing") is None
    assert snapshot(state.db_path) == before
