"""The dashboard's Feedback buttons reach the Writer.

Campaign feedback is guidance for every email written next; feedback on a
contact is used when Sellbird writes to that contact. Before this, the notes
were stored and nothing read them.
"""

import pytest
import pytest_asyncio

from sellbird.models.campaign import Campaign
from sellbird.state import StateManager
from tests.helpers.writer import RecordingBrain, prospect, writer

SEQ = [
    {
        "step": 1,
        "subject": "quick one",
        "body": "Hi {{first_name}}, who answers at {{company}}?",
        "delay_days": 0,
    }
]


@pytest_asyncio.fixture
async def state(tmp_path):
    s = StateManager(str(tmp_path / "w.db"))
    await s.init_db()
    return s


@pytest.mark.asyncio
async def test_sequence_prompt_gets_campaign_notes_but_never_one_contacts(state):
    pid = await prospect(state, "Ana")
    other = await prospect(state, "Ben")
    cid = await state.add_campaign(Campaign(id="", name="Denver roofers"))
    await state.add_feedback("campaign", cid, "Too long.\nDrop the question about reviews.")
    await state.add_feedback("contact", pid, "She is the owner's daughter; keep it warm.")
    await state.add_feedback("contact", other, "Not relevant to Ana.")

    brain = RecordingBrain(SEQ)
    await writer(brain, state, "instantly")._write_sequence([await state.get_prospect(pid)])
    [prompt] = brain.prompts
    assert "OWNER FEEDBACK" in prompt
    assert "on campaign 'Denver roofers': Too long. Drop the question about reviews." in prompt
    # The template goes to the whole batch: a note about Ana must not reach it.
    assert "owner's daughter" not in prompt and "on Ana Doe" not in prompt


@pytest.mark.asyncio
async def test_personal_email_prompt_carries_that_contacts_feedback(state):
    pid = await prospect(state, "Cara")
    await state.add_feedback("contact", pid, "Met her at the expo in May.")
    brain = RecordingBrain({"subject": "hi", "body": "Hi Cara"})
    await writer(brain, state, "gmail")._write_personal_email(await state.get_prospect(pid))
    assert "on Cara Doe: Met her at the expo in May." in brain.prompts[0]


@pytest.mark.asyncio
async def test_no_feedback_adds_nothing(state):
    pid = await prospect(state, "Dee")
    brain = RecordingBrain({"subject": "hi", "body": "Hi Dee"})
    await writer(brain, state, "gmail")._write_personal_email(await state.get_prospect(pid))
    assert "OWNER FEEDBACK" not in brain.prompts[0]


@pytest.mark.asyncio
async def test_personal_prompt_skips_other_contacts_notes(state):
    pid = await prospect(state, "Eve")
    other = await prospect(state, "Fay")
    await state.add_feedback("contact", other, "Fay only.")
    brain = RecordingBrain({"subject": "hi", "body": "Hi Eve"})
    await writer(brain, state, "gmail")._write_personal_email(await state.get_prospect(pid))
    assert "Fay only" not in brain.prompts[0]
