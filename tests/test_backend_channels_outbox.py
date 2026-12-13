"""The sender and the handler on a native mailbox, checked by the rows they
leave: the daily cap, stop-on-reply, bounces and the kill switch, the
conversation stage, and a company stopping at the first reply.

The mailbox is the recording FakeProvider; the model is StubBrain."""

import pytest

from sellbird.agents.handler import BOUNCE_COUNT_KEY, MIN_SENDS_FOR_KILL_SWITCH, Handler
from sellbird.agents.sender import KILL_SWITCH_KEY, MAX_SENDS_PER_CYCLE, Sender
from sellbird.integrations.mail_provider import InboundMessage
from sellbird.state import COLLEAGUE_REPLIED, COMPANY_STOP_KEY
from tests.helpers.backend_channels import (
    add_person,
    channel_config,
    channel_env,
    mark_sent,
    queue_email,
)
from tests.helpers.db import actions, one, rows, setting
from tests.helpers.outbox import FakeProvider, StubBrain


def sender(state, provider, **config):
    s = Sender(brain=None, state=state, config=channel_config(**config), env=channel_env())
    s.provider = provider
    s.send_pacing = False
    return s


def handler(state, provider, intent="question", **config):
    h = Handler(
        brain=StubBrain(intent=intent),
        state=state,
        config=channel_config(**config),
        env=channel_env(),
    )
    h.provider = provider
    return h


def status_of(state, item_id) -> str:
    return one(state, "SELECT status FROM outbox WHERE id = ?", (item_id,))["status"]


async def people(state, n, company_id=""):
    return [
        await add_person(state, f"person{i}@example.com", first=f"Pat{i}", company_id=company_id)
        for i in range(n)
    ]


# ── Sending: the ladder, the caps, stop-on-reply ──


@pytest.mark.asyncio
async def test_an_email_climbs_the_ladder_and_each_step_is_in_the_row(state):
    pid = await add_person(state, "pat@example.com")
    item = await queue_email(state, pid, "pat@example.com", status="pending_review")
    provider = FakeProvider()

    await sender(state, provider)._drain_due()
    assert status_of(state, item) == "pending_review" and provider.sent == []

    assert await state.approve_outbox(item) == 1
    row = one(state, "SELECT status, approved_by FROM outbox WHERE id = ?", (item,))
    assert row == {"status": "approved", "approved_by": "you"}

    await sender(state, provider)._drain_due()
    row = one(state, "SELECT * FROM outbox WHERE id = ?", (item,))
    assert (row["status"], row["message_id"], row["thread_ref"]) == ("sent", "<m1@x>", "t1")
    assert row["sent_at"] and not row["error"]
    assert await state.reject_outbox_item(item) == 0  # sent mail is never relabelled
    assert status_of(state, item) == "sent"


@pytest.mark.asyncio
async def test_the_daily_cap_counts_what_already_went_today(state):
    ids = await people(state, 5)
    earlier = await queue_email(state, ids[0], "person0@example.com")
    await mark_sent(state, earlier)
    queued = [
        await queue_email(state, pid, f"person{i + 1}@example.com") for i, pid in enumerate(ids[1:])
    ]
    provider = FakeProvider()

    await sender(state, provider, max_daily_sends=3)._drain_due()

    assert len(provider.sent) == 2
    statuses = [status_of(state, item) for item in queued]
    assert sorted(statuses) == ["approved", "approved", "sent", "sent"]  # held, not failed

    await sender(state, provider, max_daily_sends=3)._drain_due()
    assert len(provider.sent) == 2


@pytest.mark.asyncio
async def test_one_cycle_sends_at_most_its_share(state):
    ids = await people(state, MAX_SENDS_PER_CYCLE + 2)
    for i, pid in enumerate(ids):
        await queue_email(state, pid, f"person{i}@example.com")
    provider = FakeProvider()

    await sender(state, provider, max_daily_sends=100)._drain_due()

    assert len(provider.sent) == MAX_SENDS_PER_CYCLE
    assert len(rows(state, "SELECT id FROM outbox WHERE status = 'approved'")) == 2


@pytest.mark.asyncio
async def test_a_follow_up_to_someone_who_replied_is_cancelled_not_sent(state):
    pid = await add_person(state, "pat@example.com", status="replied")
    first = await queue_email(state, pid, "pat@example.com")
    await mark_sent(state, first, "<first@sender.example>")
    follow_up = await queue_email(state, pid, "pat@example.com", step=2, subject="One more idea")
    provider = FakeProvider()

    await sender(state, provider)._drain_due()

    assert provider.sent == []
    row = one(state, "SELECT status, error FROM outbox WHERE id = ?", (follow_up,))
    assert row == {"status": "cancelled", "error": "prospect status 'replied'"}


@pytest.mark.asyncio
async def test_a_paused_sender_leaves_every_row_as_it_was(state):
    pid = await add_person(state, "pat@example.com")
    item = await queue_email(state, pid, "pat@example.com")
    await state.set_setting(KILL_SWITCH_KEY, "paused for a test")
    provider = FakeProvider()

    await sender(state, provider)._run_native()

    assert provider.sent == [] and status_of(state, item) == "approved"


# ── Bounces and the kill switch ──


def bounce(in_reply_to, provider_id="b1"):
    return InboundMessage(
        provider_id=provider_id,
        from_email="mailer-daemon@sender.example",
        subject="Undelivered Mail Returned to Sender",
        body="550 5.1.1 The email account that you tried to reach does not exist.",
        in_reply_to=in_reply_to,
        is_bounce=True,
    )


async def sent_history(state, n, start=0):
    """n emails already sent, to n people (the kill switch's sample)."""
    for i in range(start, start + n):
        pid = await add_person(state, f"past{i}@example.org", first=f"Lee{i}")
        await mark_sent(state, await queue_email(state, pid, f"past{i}@example.org"))


@pytest.mark.asyncio
async def test_a_bounce_marks_the_address_and_cancels_only_that_persons_queue(state):
    pat = await add_person(state, "pat@example.com", status="contacted")
    lee = await add_person(state, "lee@example.net", first="Lee", company="Sample LLC")
    first = await queue_email(state, pat, "pat@example.com")
    await mark_sent(state, first, "<first@sender.example>")
    pats_next = await queue_email(state, pat, "pat@example.com", step=2, subject="One more idea")
    pats_draft = await queue_email(
        state, pat, "pat@example.com", step=3, subject="Last note", status="pending_review"
    )
    lees = await queue_email(state, lee, "lee@example.net")
    provider = FakeProvider()
    provider.inbound = [bounce("<first@sender.example>")]

    assert await handler(state, provider).run() is True

    prospect = one(state, "SELECT email_status, email_verified FROM prospects WHERE id = ?", (pat,))
    assert prospect == {"email_status": "invalid", "email_verified": 0}
    for item in (pats_next, pats_draft):
        row = one(state, "SELECT status, error FROM outbox WHERE id = ?", (item,))
        assert row == {"status": "cancelled", "error": "bounced"}
    assert status_of(state, lees) == "approved"
    assert await state.is_suppressed("pat@example.com")
    assert setting(state, BOUNCE_COUNT_KEY) == "1"
    assert len(actions(state, "bounce")) == 1
    assert setting(state, KILL_SWITCH_KEY) is None  # 1 of 1 sent is no sample yet


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sent,bounces,max_rate,trips",
    [
        (MIN_SENDS_FOR_KILL_SWITCH - 1, 3, 0.05, False),  # too few sends to judge
        (10, 1, 0.10, False),  # exactly at the limit is not past it
        (10, 2, 0.10, True),
        (20, 2, 0.05, True),
        (10, 5, 0.0, False),  # 0 turns the switch off
    ],
)
async def test_the_kill_switch_trips_only_past_the_bounce_rate(
    state, sent, bounces, max_rate, trips
):
    await sent_history(state, sent)
    provider = FakeProvider()
    provider.inbound = [bounce(f"<unknown{i}@sender.example>", f"b{i}") for i in range(bounces)]

    await handler(state, provider, max_bounce_rate=max_rate).run()

    assert setting(state, BOUNCE_COUNT_KEY) == str(bounces)  # unmatched bounces still count
    paused = setting(state, KILL_SWITCH_KEY)
    assert bool(paused) is trips
    if trips:
        assert paused.startswith(f"bounce rate {bounces}/{sent} exceeded {max_rate:.0%}")


@pytest.mark.asyncio
async def test_after_the_switch_trips_the_next_cycle_sends_nothing(state):
    await sent_history(state, 10)
    pat = await add_person(state, "pat@example.com", status="contacted")
    first = await queue_email(state, pat, "pat@example.com")
    await mark_sent(state, first, "<first@sender.example>")
    lee = await add_person(state, "lee@example.net", first="Lee")
    lees = await queue_email(state, lee, "lee@example.net")
    provider = FakeProvider()
    provider.inbound = [bounce("<first@sender.example>"), bounce("<gone@sender.example>", "b2")]

    await handler(state, provider).run()
    assert setting(state, KILL_SWITCH_KEY).startswith("bounce rate 2/11")

    await sender(state, provider)._run_native()
    assert provider.sent == [] and status_of(state, lees) == "approved"


# ── Replies: the stage, the queue, the company ──


def reply(body, sender_email="pat@example.com", provider_id="in1"):
    return InboundMessage(
        provider_id=provider_id,
        from_email=sender_email,
        subject="Re: Widgets for your shop",
        body=body,
        message_id=f"<{provider_id}@example.com>",
    )


async def read(state, provider, intent, *messages):
    provider.inbound = list(messages)
    assert await handler(state, provider, intent=intent).run() is True


def stage_of(state, pid) -> str:
    return one(state, "SELECT stage FROM conversations WHERE prospect_id = ?", (pid,))["stage"]


@pytest.mark.asyncio
async def test_each_reply_moves_the_conversation_along(state):
    pid = await add_person(state, "pat@example.com", status="contacted")
    provider = FakeProvider()

    await read(state, provider, "question", reply("How does it work?", provider_id="a"))
    assert stage_of(state, pid) == "engaged"
    await read(state, provider, "question", reply("Does it work for shops?", provider_id="b"))
    assert stage_of(state, pid) == "qualifying"
    await read(state, provider, "interested", reply("Nice. Is it pricey?", provider_id="c"))
    assert stage_of(state, pid) == "negotiating"
    await read(state, provider, "interested", reply("Are you available Thursday?", provider_id="d"))
    assert stage_of(state, pid) == "closing"

    convo = one(
        state, "SELECT intent, thread_json FROM conversations WHERE prospect_id = ?", (pid,)
    )
    assert convo["intent"] == "interested" and "Are you available Thursday?" in convo["thread_json"]
    assert one(state, "SELECT status FROM prospects WHERE id = ?", (pid,))["status"] == "replied"
    assert len(rows(state, "SELECT id FROM conversations")) == 1  # one thread, not four


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "intent,body,stage",
    [
        ("objection", "We already use another tool.", "qualifying"),
        ("interested", "Sounds good, let's schedule a call.", "closing"),
        ("not_interested", "We'll pass on this one.", "closed_lost"),
    ],
)
async def test_the_first_reply_sets_the_stage_its_intent_calls_for(state, intent, body, stage):
    pid = await add_person(state, "pat@example.com", status="contacted")
    await read(state, FakeProvider(), intent, reply(body))
    assert stage_of(state, pid) == stage


@pytest.mark.asyncio
async def test_a_reply_cancels_that_persons_queue_and_stops_their_company(state):
    pat = await add_person(state, "pat@example.com", company_id="co-1", status="contacted")
    lee = await add_person(state, "lee@example.com", first="Lee", company_id="co-1")
    sam = await add_person(state, "sam@example.org", first="Sam", company="Other Co")
    first = await queue_email(state, pat, "pat@example.com")
    await mark_sent(state, first, "<first@sender.example>")
    pats_next = await queue_email(state, pat, "pat@example.com", step=2, subject="One more idea")
    lees = await queue_email(state, lee, "lee@example.com")
    sams = await queue_email(state, sam, "sam@example.org")
    provider = FakeProvider()

    await read(state, provider, "question", reply("What does it cost?"))

    assert status_of(state, pats_next) == "cancelled"
    lee_row = one(state, "SELECT status, error FROM outbox WHERE id = ?", (lees,))
    assert lee_row["status"] == "cancelled"
    assert lee_row["error"].startswith(COLLEAGUE_REPLIED)
    assert setting(state, COMPANY_STOP_KEY + pat)
    assert status_of(state, sams) == "approved"

    # The next send cycle sends Sam's email and only Sam's.
    await sender(state, provider, require_approval=False)._drain_due()
    assert [m["to"] for m in provider.sent] == ["sam@example.org"]
    assert status_of(state, lees) == "cancelled"
