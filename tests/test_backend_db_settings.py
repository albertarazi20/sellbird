"""Database layer: settings, footer history, feedback, processed replies,
campaigns, conversations, the action log and usage accounting.

Each test calls one write and reads the rows back with plain sqlite3.
Data is invented (example.com, .example).
"""

import json
import sqlite3
from datetime import date, datetime

import pytest

import sellbird.state
from sellbird.models.campaign import Campaign, EmailStep
from sellbird.models.conversation import Conversation, Message
from tests.helpers.backend_db import (
    FROZEN_ISO,
    LONG_AGO,
    assert_stamped_between,
    freeze_clock,
    utcnow,
)
from tests.helpers.db import count, insert, one, rows, table
from tests.helpers.system import hold_today

pytestmark = pytest.mark.asyncio

CREATED = datetime(2026, 3, 4, 5, 6, 7)


# ── Settings ──


async def test_set_setting_inserts_then_overwrites_one_row(state):
    insert(state.db_path, "settings", key="other", value="keep", updated_at=LONG_AGO)

    before = utcnow()
    await state.set_setting("sending_paused", 1)
    await state.set_setting("sending_paused", "0")

    row = one(state.db_path, "SELECT * FROM settings WHERE key = 'sending_paused'")
    assert row["value"] == "0"
    assert_stamped_between(row["updated_at"], before, utcnow())
    assert one(state.db_path, "SELECT * FROM settings WHERE key = 'other'") == {
        "key": "other",
        "value": "keep",
        "updated_at": LONG_AGO,
    }


async def test_delete_setting_removes_only_that_key(state):
    insert(state.db_path, "settings", key="a", value="1")
    insert(state.db_path, "settings", key="b", value="2")

    await state.delete_setting("a")
    await state.delete_setting("never-there")

    assert [r["key"] for r in table(state.db_path, "settings")] == ["b"]


async def test_increment_setting_counts_and_restarts_from_garbage(state):
    assert await state.increment_setting("bounces") == 1
    assert await state.increment_setting("bounces", by=4) == 5
    assert one(state.db_path, "SELECT value FROM settings WHERE key = 'bounces'") == {"value": "5"}

    insert(state.db_path, "settings", key="broken", value="not a number")
    assert await state.increment_setting("broken", by=3) == 3
    assert one(state.db_path, "SELECT value FROM settings WHERE key = 'broken'") == {"value": "3"}


async def test_remember_footer_lines_appends_new_lines_once(state):
    key = state.FOOTER_HISTORY_KEY

    await state.remember_footer_lines(["  Example Ltd, 1 Main St ", "", "Reply stop to opt out"])
    await state.remember_footer_lines(["Reply stop to opt out", "New footer"])

    assert json.loads(
        one(state.db_path, "SELECT value FROM settings WHERE key = ?", (key,))["value"]
    ) == ["Example Ltd, 1 Main St", "Reply stop to opt out", "New footer"]


async def test_remember_footer_lines_with_nothing_new_writes_nothing(state):
    key = state.FOOTER_HISTORY_KEY
    insert(state.db_path, "settings", key=key, value='["Known"]', updated_at=LONG_AGO)
    before = table(state.db_path, "settings")

    await state.remember_footer_lines(["Known", "  "])
    await state.remember_footer_lines([])

    assert table(state.db_path, "settings") == before


@pytest.mark.parametrize("stored", ["{bad json", '{"not": "a list"}'])
async def test_footer_history_replaces_an_unreadable_value(state, stored):
    key = state.FOOTER_HISTORY_KEY
    insert(state.db_path, "settings", key=key, value=stored)

    assert await state.get_footer_history() == []
    await state.remember_footer_lines(["New footer"])

    assert one(state.db_path, "SELECT value FROM settings WHERE key = ?", (key,)) == {
        "value": '["New footer"]'
    }


async def test_remember_footer_lines_keeps_the_newest_fifty(state):
    key = state.FOOTER_HISTORY_KEY
    insert(state.db_path, "settings", key=key, value=json.dumps([f"line {n}" for n in range(50)]))

    await state.remember_footer_lines(["line 50"])

    kept = json.loads(
        one(state.db_path, "SELECT value FROM settings WHERE key = ?", (key,))["value"]
    )
    assert kept == [f"line {n}" for n in range(1, 51)]


# ── Feedback, processed replies, the action log ──


async def test_add_feedback_writes_one_row(state):
    before = utcnow()
    fid = await state.add_feedback("prospect", "p1", "Wrong person")

    row = one(state.db_path, "SELECT * FROM feedback")
    assert_stamped_between(row.pop("created_at"), before, utcnow())
    assert row == {
        "id": fid,
        "entity_type": "prospect",
        "entity_id": "p1",
        "comment": "Wrong person",
    }


async def test_mark_reply_processed_once_and_never_a_blank_id(state):
    await state.mark_reply_processed("msg-1")
    first = table(state.db_path, "processed_replies")
    await state.mark_reply_processed("msg-1")
    await state.mark_reply_processed("")

    assert table(state.db_path, "processed_replies") == first
    assert [r["reply_id"] for r in first] == ["msg-1"]


async def test_log_action_writes_one_row(state):
    before = utcnow()
    await state.log_action("bounce", "handler", {"prospect": "pat@example.com", "bounces": 2})
    await state.log_action("idle", "main")

    got = table(state.db_path, "actions")
    for row in got:
        assert_stamped_between(row.pop("created_at"), before, utcnow())
        assert len(row.pop("id")) == 12
    assert got == [
        {
            "action_type": "bounce",
            "agent": "handler",
            "details_json": '{"prospect": "pat@example.com", "bounces": 2}',
        },
        {"action_type": "idle", "agent": "main", "details_json": "{}"},
    ]


# ── Campaigns ──


async def test_add_campaign_writes_every_column(state):
    campaign = Campaign(
        id="",
        name="Plumbers, spring",
        channel="email",
        instantly_campaign_id="inst-1",
        sequence=[EmailStep(step=1, subject="Hi", body="Hello", delay_days=0)],
        status="active",
        prospect_ids=["p1", "p2"],
        created_at=CREATED,
    )

    cid = await state.add_campaign(campaign)

    assert len(cid) == 12
    assert table(state.db_path, "campaigns") == [
        {
            "id": cid,
            "name": "Plumbers, spring",
            "channel": "email",
            "instantly_campaign_id": "inst-1",
            "sequence_json": '[{"step": 1, "subject": "Hi", "body": "Hello", "delay_days": 0}]',
            "prospect_ids_json": '["p1", "p2"]',
            "status": "active",
            "created_at": CREATED.isoformat(),
        }
    ]


async def test_add_campaign_twice_with_one_id_is_refused(state):
    await state.add_campaign(Campaign(id="c1", name="First"))
    before = table(state.db_path, "campaigns")

    with pytest.raises(sqlite3.IntegrityError):
        await state.add_campaign(Campaign(id="c1", name="Second"))

    assert table(state.db_path, "campaigns") == before


async def test_update_campaign_writes_only_named_columns(state):
    insert(state.db_path, "campaigns", id="c1", name="Old", status="draft")
    insert(state.db_path, "campaigns", id="c2", name="Other", status="draft")
    other = table(state.db_path, "campaigns")[1]

    await state.update_campaign("c1", status="active", name="New")

    row = one(state.db_path, "SELECT name, status, channel FROM campaigns WHERE id = 'c1'")
    assert row == {"name": "New", "status": "active", "channel": "email"}
    assert table(state.db_path, "campaigns")[1] == other


async def test_update_campaign_refuses_other_columns_and_writes_nothing(state):
    insert(state.db_path, "campaigns", id="c1", name="Old")
    before = table(state.db_path, "campaigns")

    with pytest.raises(ValueError, match="created_at"):
        await state.update_campaign("c1", name="New", created_at="2020-01-01")
    await state.update_campaign("c1")

    assert table(state.db_path, "campaigns") == before


# ── Conversations ──


async def test_add_conversation_writes_every_column(state):
    convo = Conversation(
        id="",
        prospect_id="p1",
        campaign_id="c1",
        thread=[Message(sender="prospect", content="Sounds good", timestamp=CREATED)],
        intent="interested",
        stage="engaged",
        status="replied",
        created_at=CREATED,
        updated_at=CREATED,
    )

    cid = await state.add_conversation(convo)

    assert table(state.db_path, "conversations") == [
        {
            "id": cid,
            "prospect_id": "p1",
            "campaign_id": "c1",
            "channel": "email",
            "thread_json": json.dumps(
                [
                    {
                        "sender": "prospect",
                        "content": "Sounds good",
                        "timestamp": "2026-03-04T05:06:07",
                    }
                ]
            ),
            "intent": "interested",
            "stage": "engaged",
            "status": "replied",
            "created_at": CREATED.isoformat(),
            "updated_at": CREATED.isoformat(),
            "mailbox_id": "",
        }
    ]
    assert await state.get_conversation("missing") is None


async def test_update_conversation_writes_named_columns_and_the_time(state, monkeypatch):
    freeze_clock(monkeypatch)
    insert(state.db_path, "conversations", id="c1", prospect_id="p1", updated_at=LONG_AGO)
    insert(state.db_path, "conversations", id="c2", prospect_id="p2", updated_at=LONG_AGO)
    other = table(state.db_path, "conversations")[1]

    await state.update_conversation("c1", intent="objection", mailbox_id="mb1")

    row = one(
        state.db_path, "SELECT intent, mailbox_id, updated_at FROM conversations WHERE id = 'c1'"
    )
    assert row == {"intent": "objection", "mailbox_id": "mb1", "updated_at": FROZEN_ISO}
    assert table(state.db_path, "conversations")[1] == other


async def test_update_conversation_refuses_other_columns_and_writes_nothing(state):
    insert(state.db_path, "conversations", id="c1", prospect_id="p1", updated_at=LONG_AGO)
    before = table(state.db_path, "conversations")

    with pytest.raises(ValueError, match="id"):
        await state.update_conversation("c1", id="c9")
    await state.update_conversation("c1")

    assert table(state.db_path, "conversations") == before


# ── Usage accounting ──


async def test_increment_usage_counts_each_provider_on_todays_row(state, monkeypatch):
    today = hold_today(monkeypatch, sellbird.state, date(2026, 12, 13))
    await state.increment_usage()
    await state.increment_usage("claude")
    await state.increment_usage("codex")

    row = one(state.db_path, "SELECT date, claude_calls, codex_calls FROM usage_log")
    assert row == {"date": today.isoformat(), "claude_calls": 2, "codex_calls": 1}


async def test_increment_usage_for_an_unknown_provider_writes_nothing(state):
    with pytest.raises(KeyError):
        await state.increment_usage("gemini")

    assert count(state.db_path, "usage_log") == 0


async def test_record_usage_event_writes_every_column(state):
    assert await state.record_usage_event(
        agent="writer",
        task="write_sequence",
        session_id="s1",
        request_key="req-1",
        model="claude-test",
        input_tokens=10,
        output_tokens=20,
        cache_read_tokens=3,
        cache_creation_tokens=4,
        cost_usd=0.5,
        duration_ms=1500,
        num_turns=2,
        is_error=True,
        source="transcript",
        created_at="2026-12-12T08:00:00",
        provider="codex",
    )

    row = one(state.db_path, "SELECT * FROM usage_events")
    assert len(row.pop("id")) == 12
    assert row == {
        "created_at": "2026-12-12T08:00:00",
        "agent": "writer",
        "task": "write_sequence",
        "session_id": "s1",
        "request_key": "req-1",
        "model": "claude-test",
        "input_tokens": 10,
        "output_tokens": 20,
        "cache_read_tokens": 3,
        "cache_creation_tokens": 4,
        "cost_usd": 0.5,
        "duration_ms": 1500,
        "num_turns": 2,
        "is_error": 1,
        "source": "transcript",
        "provider": "codex",
    }


async def test_record_usage_event_dedups_on_the_request_key_only(state):
    assert await state.record_usage_event(request_key="req-1", input_tokens=5) is True
    assert await state.record_usage_event(request_key="req-1", input_tokens=99) is False
    assert await state.record_usage_event(input_tokens=1) is True
    assert await state.record_usage_event(input_tokens=1) is True

    got = rows(state.db_path, "SELECT request_key, input_tokens FROM usage_events ORDER BY rowid")
    assert got == [
        {"request_key": "req-1", "input_tokens": 5},
        {"request_key": "", "input_tokens": 1},
        {"request_key": "", "input_tokens": 1},
    ]


async def test_record_usage_event_refuses_an_unknown_provider(state):
    with pytest.raises(ValueError, match="gemini"):
        await state.record_usage_event(provider="gemini")

    assert count(state.db_path, "usage_events") == 0


async def test_usage_by_day_sums_recent_calls(state):
    await state.record_usage_event(session_id="s1", input_tokens=10, cost_usd=0.1)
    await state.record_usage_event(session_id="s1", input_tokens=5, cost_usd=0.2)
    await state.record_usage_event(session_id="s2", input_tokens=1)
    await state.record_usage_event(input_tokens=100, created_at="2020-01-01 00:00:00")

    (today,) = await state.usage_by_day(days=30)

    assert {k: today[k] for k in ("calls", "input_tokens", "cost_usd")} == {
        "calls": 2,
        "input_tokens": 16,
        "cost_usd": 0.3,
    }


async def test_get_company_by_external_id_never_matches_blank(state):
    insert(state.db_path, "companies", id="co1", external_id="")

    assert await state.get_company_by_external_id("") is None
