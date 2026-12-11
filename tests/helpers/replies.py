"""Brains for the reply handler that record what they were asked."""

import sellbird.brain as brain_mod
from tests.helpers.outbox import Cfg


class RecordingBrain:
    def __init__(self, json_reply=None, text_reply="question"):
        self.json_reply, self.text_reply, self.prompts = json_reply, text_reply, []

    def load_skills_for_agent(self, name):
        return ""

    def load_prompt(self, name, **kw):
        return "PROMPT"

    async def think_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.json_reply

    async def think(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.text_reply


class PromptBrain(RecordingBrain):
    """Records the prompt, but loads the real prompt file so the handler's
    ``{{booking}}`` and ``{{stage}}`` are checked, not a stub."""

    def load_prompt(self, name, **kwargs):
        template = (brain_mod.PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
        for key, value in kwargs.items():
            template = template.replace(f"{{{{{key}}}}}", str(value))
        return template


class OfferCfg(Cfg):
    class product(Cfg.product):
        class offer:
            goal = "book_call"
            booking_method = "calendar_link"
            booking_url = "https://cal.example/sellbird/15"
            entry = ""
            meeting_duration = "20 minutes"
            meeting_owner = "Sam"
