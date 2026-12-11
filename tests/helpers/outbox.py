"""The native sending path's stand-ins: a recording mail provider, a minimal
config, and builders for a Sender, a Handler, prospects and campaigns."""

import json
from datetime import UTC, datetime

from sellbird.integrations.mail_provider import MailProvider, SendResult
from sellbird.models.campaign import Campaign, EmailStep
from sellbird.models.prospect import Prospect


def now_iso():
    return datetime.now(UTC).replace(tzinfo=None).isoformat()


class FakeProvider(MailProvider):
    name = "fake"

    def __init__(self):
        self.sent = []
        self.inbound = []
        self.fail_next = False

    def is_configured(self):
        return True

    async def send_email(self, to_email, subject, body, thread_ref="", in_reply_to=""):
        if self.fail_next:
            self.fail_next = False
            return SendResult(ok=False, error="smtp boom")
        self.sent.append(
            {
                "to": to_email,
                "subject": subject,
                "body": body,
                "thread_ref": thread_ref,
                "in_reply_to": in_reply_to,
            }
        )
        return SendResult(ok=True, message_id=f"<m{len(self.sent)}@x>", thread_ref="t1")

    async def get_replies(self, limit=50):
        return self.inbound

    async def test_connection(self):
        return True, "fake"


class Cfg:
    class persona:
        name = "Sellbird"
        email = "sellbird@x.co"
        company = "X"
        role = "BD"
        tone = "direct"

    class product:
        name = "P"
        description = "d"
        pricing = "$"
        key_benefits = ["b"]
        objection_responses = {}

    class channels:
        class email:
            enabled = True
            provider = "smtp"
            max_daily_sends = 50
            send_to_risky = False
            require_approval = True
            max_bounce_rate = 0.05

        class linkedin:
            enabled = False


class Env:
    instantly_api_key = ""


def make_sender(state, provider, require_approval=True):
    from sellbird.agents.sender import Sender

    cfg = Cfg()
    cfg.channels.email.require_approval = require_approval
    sender = Sender(brain=None, state=state, config=cfg, env=Env())
    sender.provider = provider  # override registry lookup
    sender.send_pacing = False  # no inter-send sleeps in tests
    return sender


class StubBrain:
    """Minimal brain: canned intent + reply text, no subprocess."""

    def __init__(self, intent="question", reply="Sure, happy to help."):
        self._intent = intent
        self._reply = reply

    def load_skills_for_agent(self, *_):
        return ""

    def load_prompt(self, *_a, **_k):
        return ""

    async def think(self, prompt, session_id=None, agent="", task=""):
        return (
            self._intent
            if task == "classify_intent" or "category" in prompt.lower()
            else self._reply
        )


def make_handler(state, provider, intent="question"):
    from sellbird.agents.handler import Handler

    handler = Handler(brain=StubBrain(intent=intent), state=state, config=Cfg(), env=Env())
    handler.provider = provider
    return handler


async def seed_prospect(state, email="jane@acme.com", status="new", estatus="verified"):
    return await state.add_prospect(
        Prospect(
            first_name="Jane",
            last_name="Doe",
            title="VP",
            company="Acme",
            email=email,
            email_status=estatus,
            email_verified=(estatus == "verified"),
            status=status,
        )
    )


async def seed_campaign(state, prospect_ids):
    campaign = Campaign(
        id="",
        name="test-campaign",
        channel="email",
        sequence=[
            EmailStep(
                step=1,
                subject="hi {{first_name}}",
                body="Body for {{company}}. Question?",
                delay_days=0,
            ),
            EmailStep(step=2, subject="follow", body="Another angle {{first_name}}.", delay_days=3),
        ],
        prospect_ids=prospect_ids,
        status="draft",
    )
    campaign.id = await state.add_campaign(campaign)
    return campaign


async def logged_actions(state, action_type):
    import aiosqlite

    async with aiosqlite.connect(state.db_path) as db:
        async with db.execute(
            "SELECT details_json FROM actions WHERE action_type = ?", (action_type,)
        ) as cursor:
            return [json.loads(r[0]) for r in await cursor.fetchall()]
