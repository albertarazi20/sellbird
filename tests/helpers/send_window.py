"""Send windows: a sender with a window and a pinned clock, and recipients
placed in a city."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import sellbird.agents.sender as sender_mod
from sellbird.config import SendWindowConfig
from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from tests.helpers.outbox import make_sender

WINDOW = SendWindowConfig()  # 08:00 to 17:00, weekdays, recipient's zone


WED_0200 = datetime(2026, 10, 21, 2, 0)  # a Wednesday, 02:00 UTC


def window_sender(state, provider, monkeypatch, window=WINDOW, operator_zone="Europe/Oslo"):
    sender = make_sender(state, provider, require_approval=False)
    # The test config is a shared class: monkeypatch restores it afterwards.
    monkeypatch.setattr(sender.config.channels.email, "send_window", window, raising=False)
    monkeypatch.setattr(
        sender.config,
        "usage",
        SimpleNamespace(quiet_hours=SimpleNamespace(timezone=operator_zone)),
        raising=False,
    )
    return sender


def pin_now(monkeypatch, at: datetime):
    monkeypatch.setattr(sender_mod, "_utcnow", lambda: at)


async def seed_at(state, location: str, email: str, status="queued") -> str:
    domain = email.split("@")[1]
    company_id = await state.add_company(Company(name=domain, domain=domain, location=location))
    return await state.add_prospect(
        Prospect(
            company_id=company_id,
            first_name="Jane",
            last_name="Doe",
            title="VP",
            company=domain,
            email=email,
            email_status="verified",
            email_verified=True,
            status=status,
        )
    )


async def approved(state, pid, to, kind="sequence", step=1, campaign="c1"):
    past = (datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)).isoformat()
    return await state.add_outbox_item(
        prospect_id=pid,
        to_email=to,
        subject="hello there",
        body="A short, plain note. Question?",
        send_at=past,
        status="approved",
        campaign_id=campaign if kind == "sequence" else "",
        step=step,
        kind=kind,
    )
