"""Two dashboard rules, each checked against the database it guards.

A switch reads JSON true or false only. docs and the routes say
{"active": true|false}; bool("false") is True, so text in its place turned a
watched term or a social playbook on (or removed a term) when it said the
opposite.

Resuming an inbox is yours alone. docs/agent-app.md: "letting the agent back
in, resuming sending, ... answer only your own dashboard sign-in", never a
browser pane the agent opened. Every name and address here is made up."""

import pytest

from sellbird import social
from sellbird.mailboxes import MailboxStore
from sellbird.paths import PROJECT_ROOT
from tests.helpers.backend_api_inbound import browser, isolate, pane_headers, run
from tests.helpers.db import actions, one, snapshot
from tests.helpers.mailboxes import add_inbox

BOOK = "finished_work"  # a shipped social playbook
NOT_TRUE_OR_FALSE = ["false", "true", 0, 1, None, [], {}]
YOURS_ALONE = (
    "Only you can do this, from your own dashboard link, not from a browser pane your agent opened."
)


@pytest.fixture
def db(client, agent, tmp_path, monkeypatch):
    """Your dashboard (``client``) and the agent's key (``agent``) on one
    throwaway database, with playbooks read only from the shipped ones."""
    isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(social, "_folders", lambda: [PROJECT_ROOT / "skills"])
    return client.db_path


def _proposed_term(agent) -> str:
    """A term the agent proposed: watched, but off until you turn it on."""
    r = agent.post("/api/mentions/watches", json={"term": "Example Roofing", "kind": "brand"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


# ── A switch is JSON true or false ──


@pytest.mark.parametrize("value", NOT_TRUE_OR_FALSE)
def test_a_term_is_switched_only_by_true_or_false(db, client, agent, value):
    term = _proposed_term(agent)
    before = snapshot(db)

    r = client.post(f"/api/mentions/watches/{term}", json={"active": value})

    assert r.status_code == 400 and r.json()["success"] is False
    assert snapshot(db) == before
    assert one(db, "SELECT active FROM mention_watches WHERE id = ?", (term,)) == {"active": 0}


@pytest.mark.parametrize("value", NOT_TRUE_OR_FALSE)
def test_a_term_is_removed_only_by_true(db, client, agent, value):
    term = _proposed_term(agent)
    before = snapshot(db)

    r = client.post(f"/api/mentions/watches/{term}", json={"remove": value})

    assert r.status_code == 400 and r.json()["success"] is False
    assert snapshot(db) == before


def test_true_and_false_still_switch_and_remove_a_term(db, client, agent):
    term = _proposed_term(agent)

    def active():
        return one(db, "SELECT active FROM mention_watches WHERE id = ?", (term,), missing_ok=True)

    assert client.post(f"/api/mentions/watches/{term}", json={"active": True}).status_code == 200
    assert active() == {"active": 1}
    assert client.post(f"/api/mentions/watches/{term}", json={"active": False}).status_code == 200
    assert active() == {"active": 0}
    assert client.post(f"/api/mentions/watches/{term}", json={"remove": True}).status_code == 200
    assert active() is None


@pytest.mark.parametrize("value", NOT_TRUE_OR_FALSE)
def test_a_playbook_is_switched_only_by_true_or_false(db, client, value):
    before = snapshot(db)

    r = client.post(f"/api/social/playbooks/{BOOK}", json={"active": value})

    assert r.status_code == 400 and r.json()["success"] is False
    assert snapshot(db) == before
    assert (
        one(db, "SELECT active FROM social_playbooks WHERE key = ?", (BOOK,), missing_ok=True)
        is None
    )


def test_true_and_false_still_switch_a_playbook(db, client):
    for value, stored in ((True, 1), (False, 0)):
        r = client.post(f"/api/social/playbooks/{BOOK}", json={"active": value})
        assert r.status_code == 200, r.text
        row = one(db, "SELECT active FROM social_playbooks WHERE key = ?", (BOOK,))
        assert row == {"active": stored}


# ── Resuming an inbox is yours alone ──


@pytest.fixture
def paused(db, client, boxes):
    """An extra inbox, paused by you."""
    store = MailboxStore(str(db))

    async def setup() -> str:
        await store.init_db()
        inbox = await add_inbox(store, "two@side.example")
        await store.set_pause(inbox, "bounces rising")
        return inbox

    return run(setup())


def _paused_reason(db, inbox):
    return one(db, "SELECT paused_reason FROM mailboxes WHERE id = ?", (inbox,))["paused_reason"]


def test_a_pane_your_agent_opened_cannot_resume_an_inbox(db, client, agent, paused):
    pane = pane_headers(agent)
    before = snapshot(db)

    with browser() as http:
        refused = http.post(f"/api/inboxes/{paused}/resume", headers=pane)
        assert refused.status_code == 403
        assert refused.json() == {"success": False, "message": YOURS_ALONE}
        assert snapshot(db) == before
        assert _paused_reason(db, paused) == "bounces rising"
        # Pausing stays open to the pane.
        assert http.post(f"/api/inboxes/{paused}/pause", headers=pane).status_code == 200

    assert actions(db, "inbox_resumed") == []


def test_the_agents_key_cannot_resume_an_inbox(db, agent, paused):
    assert agent.post(f"/api/inboxes/{paused}/resume").status_code == 403
    assert _paused_reason(db, paused) == "bounces rising"
    assert actions(db, "inbox_resumed") == []


def test_you_resume_an_inbox_and_the_log_says_it_was_you(db, client, paused):
    r = client.post(f"/api/inboxes/{paused}/resume")

    assert r.status_code == 200 and r.json() == {"success": True}
    assert _paused_reason(db, paused) == ""
    assert actions(db, "inbox_resumed") == [("inbox_resumed", "you", {"inbox": "two@side.example"})]
    log = client.get("/api/agent/report", params={"limit": 50}).json()["log"]
    assert [x["who"] for x in log if x["action_type"] == "inbox_resumed"] == ["you"]
