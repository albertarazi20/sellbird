"""Precleared stand-ins (every call goes to an httpx.MockTransport), its sample
verdicts, and builders for the outbox items a check runs on."""

import json
from datetime import UTC, datetime, timedelta

import aiosqlite
import httpx

from sellbird.integrations.precleared import PreclearedClient
from tests.helpers.outbox import now_iso, seed_prospect

OK_BODY = {
    "verdict": "ok_to_email",
    "confidence": "high",
    "reasons": [
        {
            "rule_key": "gb_corporate_ok",
            "text": "Corporate subscribers need no prior consent.",
            "source_title": "PECR reg. 22",
        }
    ],
    "next_step": "Send, with a footer that says who you are and how to opt out.",
    "receipt": {"id": "cc_rcpt_OK0000000001"},
}


CONSENT_BODY = {
    "verdict": "consent_needed",
    "confidence": "high",
    "reasons": [
        {
            "rule_key": "gb_individual_consent",
            "text": "Sole traders count as individuals, so consent is needed.",
            "source_title": "PECR reg. 22(2)",
        }
    ],
    "next_step": "Do not send cold email. Get consent first.",
    "receipt": {"id": "cc_rcpt_NO0000000001"},
}


def mock_precleared(calls, body=None, status=200):
    """A Precleared stand-in that records each request."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"json": json.loads(request.content), "headers": dict(request.headers)})
        if status != 200:
            return httpx.Response(
                status, json={"error": "daily_limit", "message": "Limit reached."}
            )
        return httpx.Response(200, json=body)

    return httpx.MockTransport(handler)


def mock_status(status, body):
    """A Precleared stand-in that answers every request with one status and body."""
    return httpx.MockTransport(lambda request: httpx.Response(status, json=body))


def mock_raw(status, content):
    """A Precleared stand-in that answers every request with raw bytes."""
    return httpx.MockTransport(
        lambda request: httpx.Response(
            status,
            content=content,
            headers={"Content-Type": "application/json"},
        )
    )


def with_check(sender, transport, api_key=""):
    sender.precleared = PreclearedClient(sender_country="GB", api_key=api_key, transport=transport)
    return sender


async def queue(state, pid, step=1, kind="sequence", to="jane@acme.com", campaign="c1"):
    return await state.add_outbox_item(
        prospect_id=pid,
        to_email=to,
        subject="hello",
        body="Fine body. Question?",
        send_at=now_iso(),
        status="approved",
        campaign_id=campaign if kind == "sequence" else "",
        step=step,
        kind=kind,
    )


async def days_pass(state, days=4):
    """Move every sent email back in time, so a follow-up's gap has passed."""
    async with aiosqlite.connect(state.db_path) as db:
        await db.execute(
            "UPDATE outbox SET sent_at = datetime(sent_at, ?) WHERE status = 'sent'",
            (f"-{days} days",),
        )
        await db.commit()


async def people(state, emails):
    for email in emails:
        pid = await seed_prospect(state, email=email)
        await queue(state, pid, to=email)


async def send_at(state, email):
    item = next(i for i in await state.get_outbox(limit=500) if i["to_email"] == email)
    return datetime.fromisoformat(item["send_at"])


async def make_due_again(state):
    """Let time pass until moved-back emails are due again."""
    past = (datetime.now(UTC) - timedelta(minutes=1)).replace(tzinfo=None).isoformat()
    for item in await state.get_outbox(status="approved", limit=500):
        await state.update_outbox_item(item["id"], send_at=past)
