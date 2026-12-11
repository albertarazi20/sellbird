"""The Writer with a scripted brain, and prospects for it to write to."""

from types import SimpleNamespace

from sellbird.agents.writer import Writer
from sellbird.models.prospect import Prospect

GOOD = [
    {
        "step": 1,
        "subject": "quick one",
        "body": "Hi {{first_name}}, who answers at {{company}}?",
        "delay_days": 0,
    }
]


class FakeBrain:
    def __init__(self, reply=None, paused=""):
        self.reply = reply
        self.paused_reason = paused
        self.calls = 0

    def load_skills_for_agent(self, name):
        return ""

    def load_prompt(self, name, **kw):
        return "prompt"

    async def think_json(self, prompt, **kw):
        self.calls += 1
        return None if self.paused_reason else self.reply


async def add(state, n):
    return await state.add_prospect(
        Prospect(
            first_name=f"P{n}",
            last_name="Doe",
            title="Owner",
            company=f"Co{n}",
            industry="Roofing",
            email=f"p{n}@co{n}.test",
            email_status="verified",
        )
    )


async def status(state, pid):
    return (await state.get_prospect(pid)).status


class RecordingBrain:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def load_skills_for_agent(self, name):
        return ""

    def load_prompt(self, name, **kw):
        return "prompt"

    async def think_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.reply


def config(provider):
    return SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(provider=provider, require_approval=True)),
        product=SimpleNamespace(name="P", description="D", key_benefits=[], pricing=""),
        persona=SimpleNamespace(name="S", company="C", role="R", tone="t"),
        humanizer=SimpleNamespace(enabled=False),
    )


def writer(brain, state, provider):
    w = Writer(brain, state, config(provider))
    w.skills = ""  # run() loads these; the tests call the prompt builders directly
    return w


async def prospect(state, first):
    return await state.add_prospect(
        Prospect(
            first_name=first,
            last_name="Doe",
            title="Owner",
            company=f"{first} Co",
            industry="Roofing",
            email=f"{first.lower()}@x.test",
            email_status="verified",
        )
    )
