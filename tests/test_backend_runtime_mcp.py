"""The tools Sellbird gives the user's coding agent (sellbird/mcp_server.py),
called through the MCP server against the real dashboard app and a fresh
database. Each tool's effect is read back with SQL.

The rules under test come from CLAUDE.md and docs/agent-app.md: the agent
drafts but never approves or sends, never records consent, every tool stops
when the user switches the agent off, and a server that reaches several
workspaces writes to the workspace the call named.
"""

import json
from contextvars import ContextVar
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from starlette.middleware import Middleware
from starlette.responses import JSONResponse

import sellbird.dashboard as dash
from sellbird import dashboard_instance, mcp_server
from sellbird.dashboard_auth import load_or_create_token
from sellbird.models.prospect import Prospect
from sellbird.offer import PROPOSED_KEY
from sellbird.state import StateManager
from sellbird.workspace_home import Home, NotOnHosted, current_home
from tests.helpers.backend_runtime import AppTransport, local_sellbird, workspace
from tests.helpers.db import count, execute, one, rows, snapshot

PHONE = "+1 303 555 0147"  # 555-0100 to 0199: reserved for fiction
E164 = "+13035550147"
# The tools that answer with a card (sellbird/mcp_cards.py) rather than a dict.
CARD_TOOLS = {
    "dashboard_open",
    "dashboard_navigate",
    "show_today",
    "show_needs_you",
    "show_campaign_report",
}


@pytest_asyncio.fixture
async def sb(tmp_path, monkeypatch):
    yield await local_sellbird(tmp_path, monkeypatch)
    dash.agent_token_store.configure(dash.AGENT_TOKEN_FILE)


async def _call(server, name, args=None) -> dict:
    out = await server.call_tool(name, args or {})
    return json.loads(out.content[0].text)


async def _person(state, email="pat@example.com", **extra) -> str:
    return await state.add_prospect(
        Prospect(
            first_name="Pat",
            last_name="Example",
            email=email,
            email_status="verified",
            email_verified=True,
            title="Owner",
            company="Example Co",
            **extra,
        )
    )


# ── Leads: a record and a draft, never a send ──


@pytest.mark.asyncio
async def test_lead_add_records_the_person_and_a_lead_made_by_the_agent(sb):
    out = await _call(
        sb.server,
        "lead_add",
        {
            "email": "Pat@Example.com",
            "name": "Pat Example",
            "company": "Example Co",
            "phone": PHONE,
            "message": "Saw your site. Yes, you may text me any time.",
            "form_name": "Contact form",
        },
    )
    assert out["success"] is True and out["new_person"] is True and out["status"] == "new"

    lead = one(sb.db, "SELECT * FROM leads WHERE id = ?", (out["lead_id"],))
    assert lead["via"] == "agent"
    assert (lead["status"], lead["email"], lead["phone"]) == ("new", "pat@example.com", E164)
    assert (lead["prospect_id"], lead["form_name"]) == (out["prospect_id"], "Contact form")
    person = one(
        sb.db,
        "SELECT email, first_name, last_name, company, lead_source FROM prospects WHERE id = ?",
        (out["prospect_id"],),
    )
    assert person == {
        "email": "pat@example.com",
        "first_name": "Pat",
        "last_name": "Example",
        "company": "Example Co",
        "lead_source": "form",
    }
    # A message saying they agreed to texts records no consent, and nothing
    # is drafted or sent without an answer.
    assert count(sb.db, "consents") == 0
    assert count(sb.db, "outbox") == 0
    assert count(sb.db, "texts") == 0


@pytest.mark.asyncio
async def test_a_lead_needs_an_address_and_a_refusal_writes_nothing(sb):
    before = snapshot(sb.db)
    out = await _call(sb.server, "lead_add", {"name": "Pat Example", "message": "hi"})
    assert out["ok"] is False and out["status"] == 400
    assert "email address or a phone number" in out["message"]
    assert snapshot(sb.db) == before


@pytest.mark.asyncio
async def test_an_answer_the_agent_drafts_waits_and_the_agent_cannot_approve_it(sb):
    out = await _call(
        sb.server,
        "lead_add",
        {
            "email": "pat@example.com",
            "name": "Pat Example",
            "answer": "Hi Pat, thanks for writing.",
            "answer_subject": "Your question",
        },
    )
    assert out["answer"]["status"] == "pending_review"
    outbox_id = out["answer"]["outbox_id"]
    row = one(
        sb.db,
        "SELECT kind, status, approved_by, to_email, subject, body FROM outbox WHERE id = ?",
        (outbox_id,),
    )
    assert row == {
        "kind": "reply",
        "status": "pending_review",
        "approved_by": "",
        "to_email": "pat@example.com",
        "subject": "Your question",
        "body": "Hi Pat, thanks for writing.",
    }
    lead = one(sb.db, "SELECT status, outbox_id FROM leads WHERE id = ?", (out["lead_id"],))
    assert lead == {"status": "answered", "outbox_id": outbox_id}

    # A second draft replaces the one waiting: still one row, still waiting.
    again = await _call(
        sb.server,
        "lead_answer_draft",
        {"lead_id": out["lead_id"], "body": "Hi Pat, a better answer."},
    )
    assert again["outbox_id"] == outbox_id and again["status"] == "pending_review"
    assert rows(sb.db, "SELECT id, body, status FROM outbox") == [
        {"id": outbox_id, "body": "Hi Pat, a better answer.", "status": "pending_review"}
    ]

    # Approving is the user's alone.
    refused = await sb.client.post(f"/api/outbox/{outbox_id}/approve")
    assert refused["status"] == 403 and refused["error"] == "user_only"
    assert one(sb.db, "SELECT status, approved_by FROM outbox") == {
        "status": "pending_review",
        "approved_by": "",
    }


@pytest.mark.asyncio
async def test_an_answer_the_agent_drafts_waits_even_when_lead_answers_follow_autopilot(sb):
    """lead_add and lead_answer_draft promise the agent "cannot send it", and
    docs/inbound-leads.md says "The agent cannot approve or send an answer".
    That has to hold when the user lets Sellbird's own first answers follow
    autopilot (inbound.answers_wait_for_approval: false)."""
    text = sb.config.read_text()
    assert "require_approval: true" in text
    sb.config.write_text(
        text.replace("require_approval: true", "require_approval: false", 1)
        + "\ninbound:\n  answers_wait_for_approval: false\n"
    )
    out = await _call(
        sb.server,
        "lead_add",
        {"email": "pat@example.com", "name": "Pat Example", "answer": "Hi Pat, here you go."},
    )
    row = one(sb.db, "SELECT status, approved_by FROM outbox")
    assert row == {"status": "pending_review", "approved_by": ""}, out


# ── Texts: a draft only, and only to someone who said yes ──


@pytest.mark.asyncio
async def test_without_a_stored_yes_no_text_is_drafted_and_nothing_is_written(sb):
    before = snapshot(sb.db)
    gate = await _call(sb.server, "consent_check", {"channel": "sms", "phone": PHONE})
    assert gate["allowed"] is False and gate["code"] == "no_consent"
    out = await _call(sb.server, "text_draft", {"phone": PHONE, "body": "Hi Pat"})
    assert out["ok"] is False and out["status"] == 409 and out["code"] == "no_consent"
    assert out["message"].startswith("Not drafted:")
    assert snapshot(sb.db) == before


@pytest.mark.asyncio
async def test_with_a_stored_yes_a_text_is_drafted_and_waits_for_the_user(sb):
    pid = await _person(sb.state, phone=E164)
    # The user recorded the yes, in the dashboard.
    await sb.state.add_consent(
        phone=E164,
        channel="sms",
        status="granted",
        prospect_id=pid,
        source="form",
        evidence="Ticked 'text me' on the quote form",
        recorded_by="you",
    )
    out = await _call(sb.server, "text_draft", {"prospect_id": pid, "body": "Hi Pat, on my way."})
    assert out["success"] is True and out["status"] == "pending_review"
    text = one(
        sb.db,
        "SELECT prospect_id, phone, direction, body, status, drafted_by, sent_at FROM texts",
    )
    assert text == {
        "prospect_id": pid,
        "phone": E164,
        "direction": "out",
        "body": "Hi Pat, on my way.",
        "status": "pending_review",
        "drafted_by": "agent",
        "sent_at": None,
    }
    refused = await sb.client.post(f"/api/texts/{out['id']}/approve")
    assert refused["status"] == 403 and refused["error"] == "user_only"
    assert (one(sb.db, "SELECT status FROM texts"))["status"] == "pending_review"
    assert rows(sb.db, "SELECT recorded_by FROM consents") == [{"recorded_by": "you"}]


@pytest.mark.asyncio
async def test_the_agent_can_never_record_a_yes(sb):
    pid = await _person(sb.state, phone=E164)
    refused = await sb.client.post(
        "/api/consent",
        {
            "prospect_id": pid,
            "channel": "sms",
            "status": "granted",
            "source": "form",
            "evidence": "They said yes on the phone, honest",
        },
    )
    assert refused["status"] == 403 and refused["error"] == "user_only"
    assert count(sb.db, "consents") == 0
    assert "consent_record" not in {t.name for t in await sb.server.list_tools()}


@pytest.mark.asyncio
async def test_a_number_the_agent_blocks_is_stored_as_the_agents_and_cancels_texts(sb):
    pid = await _person(sb.state, phone=E164)
    await sb.state.add_consent(
        phone=E164, channel="sms", status="granted", prospect_id=pid, evidence="said yes in shop"
    )
    drafted = await _call(sb.server, "text_draft", {"prospect_id": pid, "body": "Hi Pat"})
    out = await _call(sb.server, "do_not_contact_number", {"phone": "(303) 555-0147"})
    assert out["success"] is True and out["phone"] == E164 and out["cancelled"] == 1
    block = one(sb.db, "SELECT phone, reason, source FROM phone_blocks")
    assert block == {"phone": E164, "reason": "manual", "source": "agent"}
    text = one(sb.db, "SELECT status FROM texts WHERE id = ?", (drafted["id"],))
    assert text["status"] != "pending_review"
    gate = await _call(sb.server, "consent_check", {"channel": "sms", "prospect_id": pid})
    assert gate["allowed"] is False and gate["code"] == "do_not_contact"


# ── Social posts: drafts from playbooks the user turned on ──


@pytest.mark.asyncio
async def test_a_post_needs_a_playbook_the_user_turned_on(sb):
    draft = {"playbook": "customer_questions", "platform": "linkedin", "body": "Q: how often?"}
    out = await _call(sb.server, "social_post_draft", draft)
    assert out["ok"] is False and "Only the user can turn it on" in out["message"]
    assert count(sb.db, "social_posts") == 0

    await sb.state.set_social_playbook("customer_questions", True)  # the user's switch
    out = await _call(sb.server, "social_post_draft", {**draft, "media_note": "photo of a van"})
    post = one(sb.db, "SELECT * FROM social_posts WHERE id = ?", (out["id"],))
    assert (post["status"], post["drafted_by"], post["platform"]) == (
        "pending_review",
        "agent",
        "linkedin",
    )
    assert (post["body"], post["media_note"]) == ("Q: how often?", "photo of a van")

    # Not approved: it can't be marked posted, and the agent can't approve it.
    marked = await _call(
        sb.server, "social_post_mark_posted", {"post_id": out["id"], "url": "https://x.example/1"}
    )
    assert marked["ok"] is False
    approve = await sb.client.post(f"/api/social/posts/{out['id']}/approve")
    assert approve["status"] == 403 and approve["error"] == "user_only"
    after = one(sb.db, "SELECT status, posted_url, approved_at FROM social_posts")
    assert after == {"status": "pending_review", "posted_url": "", "approved_at": None}
    # Turning a playbook on is the user's too.
    switch = await sb.client.post("/api/social/playbooks/finished_work", {"active": True})
    assert switch["status"] == 403
    assert rows(sb.db, "SELECT key FROM social_playbooks WHERE active = 1") == [
        {"key": "customer_questions"}
    ]


# ── Mentions ──


@pytest.mark.asyncio
async def test_a_term_the_agent_proposes_stays_off(sb):
    out = await _call(sb.server, "mention_watch_propose", {"term": "Example Co", "kind": "brand"})
    assert out["success"] is True and out["active"] is False
    watch = one(sb.db, "SELECT term, kind, active, added_by FROM mention_watches")
    assert watch == {"term": "Example Co", "kind": "brand", "active": 0, "added_by": "agent"}


@pytest.mark.asyncio
async def test_the_agent_sorts_a_mention_drafts_its_reply_and_makes_a_lead(sb):
    mention_id = await sb.state.add_mention(
        watch_id="w1",
        term="Example Co",
        watch_kind="brand",
        source="hackernews",
        url="https://news.example/item?id=1",
        title="Anyone tried Example Co?",
        body="Looking for a recommendation",
        author="pat_example",
    )
    out = await _call(
        sb.server,
        "mention_update",
        {"mention_id": mention_id, "kind": "buyer", "note": "warm", "reply": "Happy to help."},
    )
    assert out["success"] is True
    row = one(
        sb.db,
        "SELECT kind, note, reply, reply_by, status FROM mentions WHERE id = ?",
        (mention_id,),
    )
    # The agent's note doesn't mark it handled: the user still sees it as new.
    assert row == {
        "kind": "buyer",
        "note": "warm",
        "reply": "Happy to help.",
        "reply_by": "agent",
        "status": "new",
    }
    lead = await _call(sb.server, "mention_to_lead", {"mention_id": mention_id})
    assert lead["success"] is True
    made = one(sb.db, "SELECT source, via, status FROM leads")
    assert made == {"source": "mention", "via": "agent", "status": "recorded"}
    assert one(sb.db, "SELECT status, prospect_id FROM mentions") == {
        "status": "lead",
        "prospect_id": lead["prospect_id"],
    }
    assert count(sb.db, "outbox") == 0  # no address: nothing drafted or sent


# ── People: stage, meeting, deal ──


@pytest.mark.asyncio
async def test_the_agent_moves_a_stage_and_the_change_is_logged_as_its(sb):
    pid = await _person(sb.state)
    out = await _call(
        sb.server,
        "person_set_stage",
        {"prospect_id": pid, "stage": "proposal", "reason": "sent the quote"},
    )
    assert out["success"] is True and out["changed"] is True
    assert (one(sb.db, "SELECT stage FROM prospects"))["stage"] == "proposal"
    event = one(sb.db, "SELECT to_stage, changed_by, reason FROM stage_events")
    assert event == {"to_stage": "proposal", "changed_by": "agent", "reason": "sent the quote"}
    bad = await _call(sb.server, "person_set_stage", {"prospect_id": pid, "stage": "maybe"})
    assert bad["ok"] is False and bad["status"] == 400
    assert count(sb.db, "stage_events") == 1


@pytest.mark.asyncio
async def test_a_meeting_the_agent_records_stops_their_queued_email(sb):
    pid = await _person(sb.state, status="contacted")
    queued = await sb.state.add_outbox_item(
        prospect_id=pid,
        to_email="pat@example.com",
        subject="following up",
        body="Any thoughts?",
        send_at="2026-12-14T09:00:00",
        status="approved",
        campaign_id="c-1",
        step=2,
    )
    out = await _call(
        sb.server,
        "meeting_record",
        {"prospect_id": pid, "starts_at": "2026-12-20T15:00", "note": "intro call"},
    )
    assert out["success"] is True
    meeting = one(sb.db, "SELECT prospect_id, starts_at, note, recorded_by FROM meetings")
    assert meeting == {
        "prospect_id": pid,
        "starts_at": "2026-12-20T15:00:00",
        "note": "intro call",
        "recorded_by": "agent",
    }
    person = one(sb.db, "SELECT status, stage FROM prospects")
    assert person == {"status": "meeting", "stage": "meeting_booked"}
    assert (one(sb.db, "SELECT status FROM outbox WHERE id = ?", (queued,)))["status"] != (
        "approved"
    )
    late = await _call(sb.server, "meeting_record", {"prospect_id": pid, "starts_at": "soon"})
    assert late["ok"] is False and late["status"] == 400
    assert count(sb.db, "meetings") == 1


@pytest.mark.asyncio
async def test_only_the_deal_fields_the_agent_passes_change(sb):
    pid = await _person(sb.state)
    await _call(
        sb.server,
        "person_update_deal",
        {"prospect_id": pid, "value": 4000, "next_step": "send quote", "notes": "two vans"},
    )
    await _call(sb.server, "person_update_deal", {"prospect_id": pid, "next_step": "call back"})
    deal = one(sb.db, "SELECT deal_value, next_step, deal_notes FROM prospects")
    assert deal == {"deal_value": 4000, "next_step": "call back", "deal_notes": "two vans"}
    nothing = await _call(sb.server, "person_update_deal", {"prospect_id": pid})
    assert nothing["ok"] is False and nothing["status"] == 400
    missing = await _call(sb.server, "person_update_deal", {"prospect_id": "nobody", "value": 1})
    assert missing["ok"] is False and missing["status"] == 404


# ── Pausing, proposing: the agent can stop things, never start them ──


@pytest.mark.asyncio
async def test_the_agents_pause_is_stored_and_only_the_user_resumes(sb):
    out = await _call(sb.server, "sending_pause")
    assert out["paused"] is True and "Only the user can resume" in out["message"]
    stored = one(sb.db, "SELECT value FROM settings WHERE key = 'sending_paused'")
    assert stored["value"]
    resumed = await sb.client.post("/api/sending/resume")
    assert resumed["status"] == 403
    assert one(sb.db, "SELECT value FROM settings WHERE key = 'sending_paused'") == stored


@pytest.mark.asyncio
async def test_the_agent_pauses_one_inbox_with_its_reason(sb):
    execute(
        sb.db,
        "INSERT INTO mailboxes (id, address, provider, connection) "
        "VALUES ('mb-1', 'sales@example.com', 'smtp', 'smtp')",
    )
    out = await _call(sb.server, "inbox_pause", {"inbox_id": "mb-1"})
    assert out["success"] is True and out["address"] == "sales@example.com"
    row = one(sb.db, "SELECT paused_reason FROM mailboxes")
    assert row == {"paused_reason": "paused by your coding agent"}
    resumed = await sb.client.post("/api/inboxes/mb-1/resume")
    assert resumed["status"] == 403
    assert one(sb.db, "SELECT paused_reason FROM mailboxes") == row


@pytest.mark.asyncio
async def test_an_offer_the_agent_proposes_is_stored_apart_from_the_real_offer(sb):
    config_before = sb.config.read_bytes()
    out = await _call(
        sb.server, "offer_propose", {"entry": "a free  roof\ncheck", "why": "they rank 14th"}
    )
    assert out["ok"] is True
    proposed = json.loads(
        (one(sb.db, "SELECT value FROM settings WHERE key = ?", (PROPOSED_KEY,)))["value"]
    )
    assert (proposed["entry"], proposed["why"]) == ("a free roof check", "they rank 14th")
    refused = await sb.client.post("/api/offer", {"entry": "a free roof check"})
    assert refused["status"] == 403
    assert sb.config.read_bytes() == config_before  # what every email offers is unchanged


# ── The off switch stops every tool ──


def _placeholder_args(schema: dict) -> dict:
    values = {"string": "x-1", "integer": 1, "number": 1, "array": [], "boolean": False}
    args = {}
    for name in schema.get("required", []):
        prop = schema["properties"][name]
        kind = prop.get("type") or next(
            s["type"] for s in prop.get("anyOf", []) if s.get("type") != "null"
        )
        args[name] = values[kind]
    return args


@pytest.mark.asyncio
async def test_switching_the_agent_off_stops_every_tool_and_changes_nothing(sb):
    pid = await _person(sb.state, phone=E164)
    await sb.state.set_social_playbook("customer_questions", True)
    await sb.state.set_setting(dash.AGENT_ACCESS_KEY, "off")  # the user's switch
    before = snapshot(sb.db)

    tools = await sb.server.list_tools()
    assert len(tools) > 40
    answered = {}
    for tool in tools:
        args = _placeholder_args(tool.input_schema)
        args.update({k: pid for k in ("prospect_id",) if k in args})
        out = await sb.server.call_tool(tool.name, args)
        if tool.name in CARD_TOOLS:
            data = out.structured_content
            assert data["ok"] is False, tool.name
            assert "switched agent access off" in out.content[0].text, tool.name
        else:
            data = json.loads(out.content[0].text)
            assert data.get("error") == "agent_off" and data.get("status") == 403, tool.name
        answered[tool.name] = data

    assert set(answered) == {t.name for t in tools}
    assert snapshot(sb.db) == before
    logged = rows(sb.db, "SELECT DISTINCT status FROM agent_requests")
    assert logged == [{"status": 403}]
    # Every call that reached the dashboard was refused there, not skipped.
    assert count(sb.db, "agent_requests") >= len(tools)


# ── The connection to the dashboard ──


def _client(tmp_path, handler, instance="inst-1"):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    load_or_create_token(data / "agent-token")
    dashboard_instance.write(data, host="127.0.0.1", port=5555, instance=instance)
    seen = []

    def route(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/api/instance":
            return httpx.Response(200, json={"instance": "inst-1"})
        return handler(request)

    return mcp_server.CoreClient(data, transport=httpx.MockTransport(route)), seen


@pytest.mark.parametrize(
    "response, expected",
    [
        (httpx.Response(200, text="<html>not json</html>"), {}),
        (httpx.Response(200, json=[1, 2]), {"result": [1, 2]}),
        (httpx.Response(500, json=["boom"]), {"ok": False, "status": 500}),
        (
            httpx.Response(404, json={"error": "nope", "message": "No such thing."}),
            {"ok": False, "status": 404, "error": "nope", "message": "No such thing."},
        ),
    ],
)
@pytest.mark.asyncio
async def test_what_the_dashboard_answers_becomes_the_tools_answer(tmp_path, response, expected):
    client, _ = _client(tmp_path, lambda request: response)
    assert await _call(mcp_server.build_server(lambda: client), "today") == expected


@pytest.mark.asyncio
async def test_a_local_only_feature_answers_with_its_explanation(tmp_path):
    payload = NotOnHosted("process_logs").payload
    client, _ = _client(
        tmp_path, lambda r: httpx.Response(409, json={**payload, "feature": "process_logs"})
    )
    out = await _call(mcp_server.build_server(lambda: client), "today")
    assert out == {"ok": False, "message": payload["message"]}


@pytest.mark.asyncio
async def test_a_dashboard_that_stops_answering_reads_as_not_running(tmp_path):
    def down(request):
        raise httpx.ReadTimeout("slow", request=request)

    client, seen = _client(tmp_path, down)
    out = await _call(mcp_server.build_server(lambda: client), "today")
    assert out == {"ok": False, "message": mcp_server.NOT_RUNNING}
    assert seen == ["/api/instance", "/api/today"]


@pytest.mark.asyncio
async def test_an_unreachable_dashboard_never_gets_the_token(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    load_or_create_token(data / "agent-token")
    dashboard_instance.write(data, host="127.0.0.1", port=5555, instance="inst-1")
    sent = []

    def refuse(request):
        sent.append(dict(request.headers))
        raise httpx.ConnectError("refused", request=request)

    client = mcp_server.CoreClient(data, transport=httpx.MockTransport(refuse))
    out = await _call(mcp_server.build_server(lambda: client), "stats")
    assert out == {"ok": False, "message": mcp_server.NOT_RUNNING}
    assert len(sent) == 1 and "authorization" not in sent[0]


@pytest.mark.asyncio
async def test_an_unexpected_failure_never_reaches_the_agent(tmp_path):
    def broken(request):
        raise RuntimeError("secret detail from inside")

    client, _ = _client(tmp_path, broken)
    out = await _call(mcp_server.build_server(lambda: client), "today")
    assert out == {"ok": False, "message": mcp_server.NOT_RUNNING}
    hosted = mcp_server.build_server(lambda: client, unavailable_message="Try again soon.")
    assert await _call(hosted, "today") == {"ok": False, "message": "Try again soon."}


def test_an_ipv6_dashboard_address_is_bracketed():
    assert mcp_server.base_url("::1", 5555) == "http://[::1]:5555/"
    assert mcp_server.base_url("[::1]", 5555) == "http://[::1]:5555/"
    assert mcp_server.base_url("127.0.0.1", 80) == "http://127.0.0.1:80/"


# ── Several workspaces: each call writes where it says ──


class _OwnDashboard(httpx.AsyncBaseTransport):
    """One workspace's own dashboard process: the app, answering with this
    workspace's database and agent token."""

    def __init__(self, data):
        self.data = data
        self.inner = httpx.ASGITransport(app=dash.app)
        self.paths: list[str] = []

    async def handle_async_request(self, request):
        self.paths.append(request.url.path)
        saved = dash.DB_PATH
        dash.DB_PATH = self.data / "sellbird.db"
        dash.agent_token_store.configure(self.data / "agent-token")
        try:
            return await self.inner.handle_async_request(request)
        finally:
            dash.DB_PATH = saved


@pytest_asyncio.fixture
async def spaces(sb, tmp_path):
    found = {}
    for key in ("a", "b"):
        data, _ = workspace(tmp_path / key)
        await StateManager(str(data / "sellbird.db")).init_db()
        found[key] = SimpleNamespace(
            data=data, db=data / "sellbird.db", transport=_OwnDashboard(data)
        )

    async def resolve(name):
        key = (name or "a").lower()
        if key not in found:
            raise mcp_server.WorkspaceNotFound(f"No workspace called {name}.")
        return {"id": key, "name": key.upper()}

    current = ContextVar("workspace")
    clients = {k: mcp_server.CoreClient(s.data, transport=s.transport) for k, s in found.items()}
    server = mcp_server.build_server(
        lambda: clients[current.get()["id"]],
        workspace_arg=mcp_server.WorkspaceArg(resolve=resolve, current=current),
    )
    return SimpleNamespace(server=server, current=current, **found)


@pytest.mark.asyncio
async def test_a_tool_writes_to_the_workspace_it_names_and_no_other(spaces):
    lead = {"email": "pat@example.com", "name": "Pat Example"}
    out = await _call(spaces.server, "lead_add", {**lead, "workspace": "B"})
    assert out["success"] is True
    assert out[mcp_server.RESULT_WORKSPACE_KEY] == {"id": "b", "name": "B"}
    assert rows(spaces.b.db, "SELECT email, via FROM leads") == [
        {"email": "pat@example.com", "via": "agent"}
    ]
    assert count(spaces.a.db, "leads") == 0

    default = await _call(spaces.server, "lead_add", {**lead, "email": "sam@example.com"})
    assert default[mcp_server.RESULT_WORKSPACE_KEY]["id"] == "a"
    assert rows(spaces.a.db, "SELECT email FROM leads") == [{"email": "sam@example.com"}]
    assert count(spaces.b.db, "leads") == 1
    assert spaces.current.get(None) is None  # the workspace doesn't leak past the call


@pytest.mark.asyncio
async def test_an_unknown_workspace_is_refused_before_any_request(spaces):
    before = (snapshot(spaces.a.db, skip=()), snapshot(spaces.b.db, skip=()))
    out = await _call(
        spaces.server, "lead_add", {"email": "pat@example.com", "workspace": "elsewhere"}
    )
    assert out == {"ok": False, "message": "No workspace called elsewhere."}
    assert spaces.a.transport.paths == spaces.b.transport.paths == []
    assert (snapshot(spaces.a.db, skip=()), snapshot(spaces.b.db, skip=())) == before


@pytest.mark.asyncio
async def test_switching_the_agent_off_in_one_workspace_leaves_the_other(spaces):
    await StateManager(str(spaces.a.db)).set_setting(dash.AGENT_ACCESS_KEY, "off")
    off = await _call(spaces.server, "lead_add", {"email": "pat@example.com", "workspace": "a"})
    assert off["error"] == "agent_off"
    on = await _call(spaces.server, "lead_add", {"email": "pat@example.com", "workspace": "b"})
    assert on["success"] is True
    assert (count(spaces.a.db, "leads"), count(spaces.b.db, "leads")) == (0, 1)


# ── A server running Sellbird for others: build_app with a home ──


class _HostedSignIn:
    """A server's own sign-in, in DashboardGuard's place: the agent of the
    request's home, by that home's agent token."""

    def __init__(self, app, tokens):
        self.app = app
        self.tokens = tokens

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        given = dict(scope["headers"]).get(b"authorization", b"").decode()
        expected = self.tokens.get(str(current_home().root))
        if given == f"Bearer {expected}":
            scope.setdefault("state", {})["principal"] = "agent"
        elif scope["path"] != "/api/instance":
            return await JSONResponse({"error": "signed_out"}, 401)(scope, receive, send)
        return await self.app(scope, receive, send)


@pytest_asyncio.fixture
async def hosted(sb, tmp_path):
    homes, tokens = {}, {}
    for key in ("a", "b"):
        root = tmp_path / f"home-{key}"
        data, token = workspace(root)
        await StateManager(str(data / "sellbird.db")).init_db()
        tokens[str(root)] = token
        homes[key] = SimpleNamespace(root=root, data=data, db=data / "sellbird.db")
    for space in homes.values():
        app = dash.build_app(guard=Middleware(_HostedSignIn, tokens=tokens))
        app.state.home = Home.for_root(space.root)
        client = mcp_server.CoreClient(space.data, transport=AppTransport(app))
        space.server = mcp_server.build_server(lambda c=client: c)
    return SimpleNamespace(default_db=sb.db, **homes)


@pytest.mark.asyncio
async def test_a_built_app_writes_each_call_to_its_homes_database(hosted):
    """docs/extensions.md: set app.state.home and "each request runs with that
    home's files and database"."""
    out = await _call(hosted.b.server, "lead_add", {"email": "pat@example.com"})
    assert out.get("success") is True, out
    where = {
        "process default": rows(hosted.default_db, "SELECT via FROM leads"),
        "home a": rows(hosted.a.db, "SELECT via FROM leads"),
        "home b": rows(hosted.b.db, "SELECT via FROM leads"),
    }
    assert where == {"process default": [], "home a": [], "home b": [{"via": "agent"}]}


@pytest.mark.asyncio
async def test_a_built_app_honours_its_own_homes_off_switch(hosted):
    await StateManager(str(hosted.b.db)).set_setting(dash.AGENT_ACCESS_KEY, "off")
    out = await _call(hosted.b.server, "lead_add", {"email": "pat@example.com"})
    assert out.get("error") == "agent_off", out
    for db in (hosted.default_db, hosted.a.db, hosted.b.db):
        assert count(db, "leads") == 0
