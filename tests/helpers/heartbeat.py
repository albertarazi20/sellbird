"""The heartbeat (sellbird.main) with every agent stubbed: each records that it
ran, and the run stops after sending."""

from types import SimpleNamespace

import sellbird.agents.sender as sender_mod

BASE = {
    "persona": {
        "name": "H",
        "company": "A",
        "role": "B",
        "email": "e",
        "linkedin": "",
        "tone": "t",
    },
    "product": {
        "name": "P",
        "description": "D",
        "pricing": "$1",
        "key_benefits": [],
        "objection_responses": {},
    },
    "icp": {"industries": [], "company_size": "", "titles": [], "geography": []},
}


class _Brain:
    provider_label = "Claude"
    model = ""
    paused_reason = None

    def __init__(self, *a, **k):
        pass

    async def preflight(self):
        return None

    async def is_within_budget(self, *a, **k):
        return True


def patch_heartbeat(monkeypatch, cfg, state, calls, stop):
    import sellbird.agents.analyst
    import sellbird.agents.handler
    import sellbird.agents.scout
    import sellbird.agents.writer
    import sellbird.main as main_mod

    def agent(name):
        class Agent:
            is_native = True

            def __init__(self, *a, **k):
                pass

            async def run(self):
                calls.append(name)
                if name == "send":
                    stop.set()
                return True

            async def cold_due_in_window(self):  # the real check has its own tests
                return bool(await state.get_outbox(status="approved", limit=1))

        return Agent

    async def stop_instead_of_sleeping(seconds, event):
        event.set()
        return True

    monkeypatch.setattr(main_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(main_mod, "load_env", lambda: SimpleNamespace())
    monkeypatch.setattr(main_mod, "StateManager", lambda: state)
    monkeypatch.setattr(main_mod, "Brain", _Brain)
    monkeypatch.setattr(main_mod, "in_quiet_hours", lambda c: True)
    monkeypatch.setattr(main_mod, "_interruptible_sleep", stop_instead_of_sleeping)
    monkeypatch.setattr(sellbird.agents.scout, "Scout", agent("prospect"))
    monkeypatch.setattr(sellbird.agents.writer, "Writer", agent("write"))
    monkeypatch.setattr(sender_mod, "Sender", agent("send"))
    monkeypatch.setattr(sellbird.agents.handler, "Handler", agent("replies"))
    monkeypatch.setattr(sellbird.agents.analyst, "Analyst", agent("analyze"))
    return main_mod


def instantly_with_a_draft_and_an_open_conversation(monkeypatch, state, calls, stop, read_ok):
    from sellbird.agents import handler as handler_mod
    from sellbird.config import SellbirdConfig

    cfg = SellbirdConfig(
        **BASE, channels={"email": {"provider": "instantly", "require_approval": False}}
    )
    main_mod = patch_heartbeat(monkeypatch, cfg, state, calls, stop)
    monkeypatch.setattr(main_mod, "in_quiet_hours", lambda c: False)
    monkeypatch.setattr(sender_mod.Sender, "is_native", False)

    async def read(self):
        calls.append("replies")
        return read_ok

    monkeypatch.setattr(handler_mod.Handler, "run", read)
    return main_mod


async def draft_and_open_conversation(state):
    from sellbird.models.campaign import Campaign
    from sellbird.models.conversation import Conversation

    await state.add_campaign(Campaign(id="", name="c"))
    await state.add_conversation(
        Conversation(id="", prospect_id="p", campaign_id="", channel="email")
    )
