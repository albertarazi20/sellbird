"""The dashboard's routes about your coding agent, each checked against what
they really change: the off switch, the agent screen and its report, the
Connect buttons, the agent's browser pane (codes, sessions, sign-out), the
"go to" channel and its card passes, the test webhook, the email-records
check and the public instance id.

The rules under test (CLAUDE.md, sellbird/agent_policy.py): switching the agent
off is stored and logged, refuses every agent call from that moment and leaves
no row behind, and only your own sign-in switches it back on; a pane the agent
opened is never you for what gives the agent more reach; a test webhook is
signed and carries nothing about a person; DNS is only read. Nothing here
reaches the network: webhooks go to httpx.MockTransport and DNS answers are
made up. Every name, address and number is fictional."""

import json
import time
from types import SimpleNamespace

import httpx
import pytest

import sellbird.dashboard as dash
from sellbird import connect, events
from sellbird import dashboard_auth as auth
from sellbird import deliverability as d
from sellbird.paths import PROJECT_ROOT
from tests.helpers.backend_api_inbound import (
    PERSON,
    add_person,
    add_yes,
    agent_calls,
    browser,
    isolate,
    pane_headers,
    use_config,
)
from tests.helpers.db import actions, count, execute, setting, snapshot

TAB = "tab0123456789ab"
OTHER_TAB = "tabzyxwvutsrq98"
SECRET = "whsec_test_not_a_real_secret_0123456789"
NOT_A_PAGE = {"ok": False, "message": "That isn't a page."}


@pytest.fixture
def db(client, agent, tmp_path, monkeypatch):
    """A throwaway dashboard: its own config, pane sessions, "go to" bus and
    card passes, and no engine running."""
    isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(dash, "_check_sellbird_pid", lambda: None)
    return client.db_path


def _access(db) -> str | None:
    return setting(db, "agent_access")


def _off(client):
    r = client.post("/api/agent/access", json={"access": "off"})
    assert r.status_code == 200
    return r.json()


def _user_pane(client) -> dict:
    """A pane signed in with a link you made (works while the agent is off)."""
    code = client.post("/api/pane/code", json={}).json()["code"]
    with browser() as http:
        token = http.post(auth.PANE_PATH, json={"code": code}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


# ── POST /api/agent/access: the off switch ──


def test_switching_the_agent_off_is_stored_logged_and_signs_its_panes_out(db, client, agent):
    pane = pane_headers(agent)
    assert _access(db) is None

    assert _off(client) == {"success": True, "access": "off", "panes_signed_out": 1}

    assert _access(db) == "off"
    assert actions(db, "agent_access_off") == [
        ("agent_access_off", "dashboard", {"panes_signed_out": 1})
    ]
    assert client.get("/api/pane/sessions").json() == {"sessions": []}
    assert client.get("/api/agent").json()["access"] == "off"
    with browser() as http:
        assert http.get("/api/agent", headers=pane).status_code == 401  # that pane is gone


def test_only_your_own_sign_in_lets_the_agent_back_in(db, client, agent):
    # The agent can't switch itself off either: the switch is yours.
    r = agent.post("/api/agent/access", json={"access": "off"})
    assert r.status_code == 403 and r.json()["error"] == "user_only"
    assert _access(db) is None and actions(db) == []

    _off(client)
    pane = _user_pane(client)

    with browser() as http:
        r = http.post("/api/agent/access", json={"access": "on"}, headers=pane)
    assert r.status_code == 403
    r = agent.post("/api/agent/access", json={"access": "on"})
    assert r.status_code == 403 and r.json()["error"] == "agent_off"
    assert _access(db) == "off"
    assert [a[0] for a in actions(db) if a[0].startswith("agent_access")] == ["agent_access_off"]

    r = client.post("/api/agent/access", json={"access": "on"})
    assert r.json() == {"success": True, "access": "on", "panes_signed_out": 0}
    assert _access(db) == ""
    assert actions(db, "agent_access_on") == [
        ("agent_access_on", "dashboard", {"panes_signed_out": 0})
    ]
    assert agent.get("/api/agent/report").status_code == 200  # back in
    with browser() as http:  # switching on signs nobody out
        assert http.get("/api/agent", headers=pane).status_code == 200


@pytest.mark.parametrize(
    "body", [{"access": "maybe"}, {}, {"access": 5}, {"access": None}, {"access": ""}]
)
def test_a_bad_switch_value_changes_nothing(db, client, agent, body):
    pane = pane_headers(agent)
    before = snapshot(db)

    r = client.post("/api/agent/access", json=body)

    assert r.status_code == 400
    assert snapshot(db) == before
    assert len(client.get("/api/pane/sessions").json()["sessions"]) == 1
    with browser() as http:
        assert http.get("/api/agent", headers=pane).status_code == 200


def test_while_the_agent_is_off_none_of_its_writes_leave_a_row(db, client, agent):
    add_person(db)
    add_yes(db)
    # With access on, the same kind of call does land: the gate is what stops it.
    assert agent.post("/api/phone-blocks", json={"phone": "+13035550177"}).status_code == 200
    assert count(db, "phone_blocks") == 1

    _off(client)
    before = snapshot(db)
    calls = [
        ("/api/leads", {"email": "lee@example.com", "name": "Lee Example"}),
        ("/api/texts", {"prospect_id": PERSON, "body": "Hi Pat, it's Sam from Example Co."}),
        ("/api/mentions/watches", {"term": "Example Roofing Co"}),
        ("/api/phone-blocks", {"phone": "+13035550188"}),
        ("/api/social/posts", {"playbook": "linkedin", "platform": "linkedin", "body": "Hello"}),
        ("/api/pane/code", {}),
        ("/api/navigate/pass", {}),
        ("/api/sending/pause", {}),
    ]
    for path, body in calls:
        r = agent.post(path, json=body)
        assert r.status_code == 403, path
        assert r.json()["error"] == "agent_off", path

    assert snapshot(db) == before
    assert setting(db, "sending_paused") is None
    assert client.get("/api/pane/sessions").json() == {"sessions": []}
    assert agent_calls(db) == [("POST", "/api/phone-blocks", 200)] + [
        ("POST", path, 403) for path, _ in calls
    ]


# ── GET /api/agent: the Your agent screen ──


def test_the_agent_screen_reads_the_switch_panes_key_and_every_call(db, client, agent):
    first = client.get("/api/agent").json()
    assert first["access"] == "on" and first["has_token"] is True
    assert first["panes"] == [] and first["requests"] == [] and first["last_seen"] == ""
    assert first["reads"] == len({p for m, p in dash.agent_policy.AGENT_ROUTES if m == "GET"})
    assert "Pause all sending" in first["may_do"]

    assert agent.get("/api/agent/report").status_code == 200
    assert agent.post("/api/agent/access", json={"access": "off"}).status_code == 403
    assert agent.get("/api/agent").status_code == 403  # the screen is yours to read
    pane_headers(agent)

    shown = client.get("/api/agent").json()
    stored = agent_calls(db)
    assert stored == [
        ("GET", "/api/agent/report", 200),
        ("POST", "/api/agent/access", 403),
        ("GET", "/api/agent", 403),
        ("POST", "/api/pane/code", 200),
    ]
    assert [(r["method"], r["path"], r["status"]) for r in shown["requests"]] == stored[::-1]
    assert shown["last_seen"] == shown["requests"][0]["created_at"]
    assert all("body" not in r for r in shown["requests"])
    assert len(shown["panes"]) == 1


# ── GET /api/agent/report ──


def test_the_report_says_off_and_tells_your_actions_from_the_agents(db, client, agent):
    agent.post("/api/pane/code", json={})  # logged as the agent's
    _off(client)  # logged as yours
    assert agent.get("/api/agent/report").status_code == 403
    assert _access(db) == "off"
    assert [(a.action_type, a.agent) for a in actions(db)] == [
        ("pane_link_made", "agent"),
        ("agent_access_off", "dashboard"),
    ]

    report = client.get("/api/agent/report").json()
    assert report["chip"] == "off" and report["engine_running"] is False
    lines = {x["action_type"]: x for x in report["log"]}
    assert lines["agent_access_off"]["who"] == "you"
    assert lines["agent_access_off"]["by"] == "dashboard"
    assert lines["pane_link_made"]["who"] == "agent"
    assert lines["pane_link_made"]["via"] == "key"
    # The agent's own call for that link is the same thing, not a second line.
    assert "agent_call" not in lines

    client.post("/api/agent/access", json={"access": "on"})
    assert _access(db) == ""
    assert actions(db, "agent_access_on") == [
        ("agent_access_on", "dashboard", {"panes_signed_out": 0})
    ]
    report = client.get("/api/agent/report").json()
    assert report["chip"] == "connected"  # it called in the last week, no engine running
    assert len(client.get("/api/agent/report?limit=1").json()["log"]) == 1
    assert len(client.get("/api/agent/report?limit=0").json()["log"]) == 1  # at least one


# ── GET + POST /api/agents/connect ──


@pytest.fixture
def connect_calls(monkeypatch):
    calls = []

    def states():
        calls.append(("states",))
        return [{"agent": "claude-desktop", "state": "connected"}]

    def apply_one(agent_name, action):
        calls.append((agent_name, action))
        if (agent_name, action) == ("claude-desktop", "connect"):
            return {"success": True, "message": "Connected. Quit and reopen Claude."}
        return {"success": False, "message": "Unknown agent or action."}

    monkeypatch.setattr(connect, "agent_states", states)
    monkeypatch.setattr(connect, "apply_one", apply_one)
    return calls


def test_each_connect_click_is_logged_with_how_it_went(db, client, connect_calls):
    listed = client.get("/api/agents/connect")
    assert listed.json() == {
        "agents": [{"agent": "claude-desktop", "state": "connected"}],
        "folder": str(PROJECT_ROOT),
    }

    ok = client.post("/api/agents/connect", json={"agent": "claude-desktop", "action": "connect"})
    bad = client.post("/api/agents/connect", json={"agent": "codex", "action": "explode"})
    empty = client.post("/api/agents/connect", json={})

    assert ok.status_code == 200 and ok.json()["success"] is True
    assert bad.status_code == 400 and bad.json()["success"] is False
    assert empty.status_code == 400
    assert connect_calls == [
        ("states",),
        ("claude-desktop", "connect"),
        ("codex", "explode"),
        ("", ""),
    ]
    assert actions(db, "agent_connect") == [
        ("agent_connect", "user", {"agent": "claude-desktop", "action": "connect", "ok": True}),
        ("agent_connect", "user", {"agent": "codex", "action": "explode", "ok": False}),
        ("agent_connect", "user", {"agent": "", "action": "", "ok": False}),
    ]


def test_a_refused_connect_click_runs_nothing_and_logs_nothing(db, client, agent, connect_calls):
    body = {"agent": "claude-desktop", "action": "connect"}
    pane = pane_headers(agent)

    assert agent.get("/api/agents/connect").status_code == 403
    r = agent.post("/api/agents/connect", json=body)
    assert r.status_code == 403 and r.json()["error"] == "user_only"
    with browser() as http:
        assert http.get("/api/agents/connect", headers=pane).status_code == 403
        assert http.post("/api/agents/connect", json=body, headers=pane).status_code == 403

    assert connect_calls == []
    assert actions(db, "agent_connect") == []
    assert ("POST", "/api/agents/connect", 403) in agent_calls(db)


# ── POST /api/pane/code ──


def test_a_pane_link_is_logged_as_whoever_asked_for_it(db, client, agent):
    from_agent = agent.post("/api/pane/code", json={}).json()
    from_you = client.post("/api/pane/code", json={}).json()

    assert from_agent["expires_in"] == auth.CODE_SECONDS == from_you["expires_in"]
    assert actions(db, "pane_link_made") == [
        ("pane_link_made", "agent", {}),
        ("pane_link_made", "user", {}),
    ]
    logged = json.dumps(actions(db)) + json.dumps(agent_calls(db))
    assert from_agent["code"] not in logged and from_you["code"] not in logged


def test_a_pane_cant_make_links_and_the_eleventh_open_code_is_refused(db, client, agent):
    pane = pane_headers(agent)  # one code made and used
    with browser() as http:
        r = http.post("/api/pane/code", json={}, headers=pane)
    assert r.status_code == 403
    assert len(actions(db, "pane_link_made")) == 1

    for _ in range(auth.MAX_OPEN_CODES):
        assert agent.post("/api/pane/code", json={}).status_code == 200
    r = agent.post("/api/pane/code", json={})
    assert r.status_code == 429
    assert len(actions(db, "pane_link_made")) == 1 + auth.MAX_OPEN_CODES

    # Signing panes out also clears the open codes, so links can be made again.
    client.post("/api/pane/sign-out", json={})
    assert agent.post("/api/pane/code", json={}).status_code == 200


# ── GET /api/pane/sessions + POST /api/pane/sign-out ──


def test_pane_sessions_lists_each_pane_and_sign_out_ends_them_and_their_links(db, client, agent):
    assert client.get("/api/pane/sessions").json() == {"sessions": []}
    pane = pane_headers(agent)
    outstanding = agent.post("/api/pane/code", json={}).json()["code"]

    (session,) = client.get("/api/pane/sessions").json()["sessions"]
    assert 719 <= session["minutes_left"] <= 720
    assert abs(session["since"] - time.time()) < 60
    assert set(session) == {"since", "minutes_left"}  # never the token

    # The agent can neither see nor end your panes.
    assert agent.get("/api/pane/sessions").status_code == 403
    assert agent.post("/api/pane/sign-out", json={}).status_code == 403
    assert len(client.get("/api/pane/sessions").json()["sessions"]) == 1
    assert actions(db, "panes_signed_out") == []
    with browser() as http:
        assert http.get("/api/agent", headers=pane).status_code == 200

    assert client.post("/api/pane/sign-out", json={}).json() == {"success": True, "signed_out": 1}

    assert actions(db, "panes_signed_out") == [("panes_signed_out", "user", {"count": 1})]
    assert client.get("/api/pane/sessions").json() == {"sessions": []}
    with browser() as http:
        assert http.get("/api/agent", headers=pane).status_code == 401
        assert http.post(auth.PANE_PATH, json={"code": outstanding}).status_code == 401


# ── POST /api/navigate/pass and the card route it opens ──


def test_a_pane_cant_make_a_card_pass_and_passes_stop_while_the_agent_is_off(db, client, agent):
    pane = pane_headers(agent)
    with browser() as http:
        assert http.post("/api/navigate/pass", json={}, headers=pane).status_code == 403

    ticket = client.post("/api/navigate/pass", json={}).json()["pass"]
    card = {"pass": ticket, "page": "outbox"}

    def click():
        with browser() as http:
            return http.post(auth.CARD_NAV_PATH, json=card, headers={"Origin": "null"})

    assert click().status_code == 200
    _off(client)
    r = click()
    assert r.status_code == 403 and "expired" in r.json()["message"]
    client.post("/api/agent/access", json={"access": "on"})
    assert click().json() == {"ok": True, "delivered": False, "open_tabs": 0, "page": "outbox"}


# ── POST /api/navigate, GET /api/navigate/next, POST /api/navigate/ack ──


def test_a_page_sent_to_an_open_tab_is_what_the_tab_reads_back(db, client, agent, monkeypatch):
    monkeypatch.setattr(dash._NavBus, "ACK_SECONDS", 0)  # no tab answers here; don't wait

    assert client.get(f"/api/navigate/next?after=-1&tab={TAB}").json() == {"seq": 0}
    r = agent.post("/api/navigate", json={"page": "Inbound"})
    assert r.json() == {"ok": True, "delivered": False, "open_tabs": 1, "page": "leads"}

    assert client.get(f"/api/navigate/next?after=0&tab={TAB}").json() == {
        "seq": 1,
        "page": "leads",
    }
    # A tab that is ahead (a restarted dashboard) just learns where things stand.
    assert client.get(f"/api/navigate/next?after=99&tab={TAB}").json() == {"seq": 1}


@pytest.mark.parametrize(
    "page",
    [
        "settings/../../etc",
        "javascript:alert(1)",
        "https://example.com/",
        "person/" + "x" * 65,
        "person/p1/../../today",
    ],
)
def test_something_that_isnt_a_page_pushes_nothing(db, client, agent, monkeypatch, page):
    monkeypatch.setattr(dash._NavBus, "ACK_SECONDS", 0)
    client.get(f"/api/navigate/next?after=-1&tab={TAB}")

    r = agent.post("/api/navigate", json={"page": page})

    assert r.status_code == 400 and r.json() == NOT_A_PAGE
    assert client.get(f"/api/navigate/next?after=-1&tab={TAB}").json() == {"seq": 0}


def test_an_ack_counts_only_from_a_real_tab_for_the_page_just_sent(db, client, agent, monkeypatch):
    monkeypatch.setattr(dash._NavBus, "ACK_SECONDS", 0)

    def go(page):
        return agent.post("/api/navigate", json={"page": page}).json()

    # Nothing sent yet: an ack opens no tab.
    assert client.post("/api/navigate/ack", json={"seq": 0, "tab": OTHER_TAB}).json() == {
        "ok": True
    }
    assert go("today")["open_tabs"] == 0

    client.get(f"/api/navigate/next?after=-1&tab={TAB}")
    assert go("today")["open_tabs"] == 1  # seq 1
    for body in (
        {"seq": 1, "tab": "x"},  # not a tab id
        {"seq": 0, "tab": OTHER_TAB},  # not the page just sent
        {"seq": "one", "tab": OTHER_TAB},
        {"tab": OTHER_TAB},
    ):
        assert client.post("/api/navigate/ack", json=body).json() == {"ok": True}
    assert agent.post("/api/navigate/ack", json={"seq": 1, "tab": OTHER_TAB}).status_code == 403
    assert go("outbox")["open_tabs"] == 1  # seq 2

    client.post("/api/navigate/ack", json={"seq": 1, "tab": OTHER_TAB})  # stale now
    assert go("leads")["open_tabs"] == 1  # seq 3

    client.post("/api/navigate/ack", json={"seq": 3, "tab": OTHER_TAB})
    assert go("texts")["open_tabs"] == 2  # seq 4
    assert client.get(f"/api/navigate/next?after=3&tab={TAB}").json() == {
        "seq": 4,
        "page": "texts",
    }


# ── GET /api/events + POST /api/events/test ──


def _hooks(monkeypatch, answer):
    """Every webhook request goes to ``answer`` (a MockTransport handler)."""
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return answer(request)

    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    return seen


def test_a_test_ping_is_signed_carries_no_person_and_skips_a_broken_endpoint(
    db, client, tmp_path, monkeypatch
):
    add_person(db)
    use_config(
        monkeypatch,
        tmp_path,
        webhooks=[
            {"url": "https://hooks.example.com/in"},
            {"url": "https://unsigned.example.com/in", "secret_env": "SELLBIRD_TEST_UNSET"},
            {"url": "http://plain.example.com/in"},
        ],
    )
    monkeypatch.setenv("SELLBIRD_WEBHOOK_SECRET", SECRET)
    monkeypatch.delenv("SELLBIRD_TEST_UNSET", raising=False)
    seen = _hooks(monkeypatch, lambda request: httpx.Response(200))
    before = snapshot(db)

    r = client.post("/api/events/test", json={})

    assert r.status_code == 200
    results = r.json()["results"]
    assert results[0] == {"host": "hooks.example.com", "ok": True, "detail": "answered 200"}
    assert results[1]["host"] == "unsigned.example.com" and results[1]["ok"] is False
    assert "SELLBIRD_TEST_UNSET is not set" in results[1]["detail"]
    assert results[2]["host"] == "plain.example.com" and results[2]["ok"] is False
    assert "https://" in results[2]["detail"]

    (sent,) = seen  # the two with a problem were never contacted
    assert str(sent.url) == "https://hooks.example.com/in"
    assert events.verify_signature(SECRET, sent.content, sent.headers["Sellbird-Signature"])
    assert not events.verify_signature(
        "whsec_wrong", sent.content, sent.headers["Sellbird-Signature"]
    )
    payload = json.loads(sent.content)
    assert payload["type"] == "test.ping" and sent.headers["Sellbird-Event"] == "test.ping"
    assert (
        payload["id"].startswith("evt_test_") and sent.headers["Sellbird-Delivery"] == payload["id"]
    )
    assert payload["data"] == {"message": "A test event from your Sellbird dashboard."}
    assert b"pat@example.com" not in sent.content and b"Pat" not in sent.content
    assert snapshot(db) == before  # a ping is not an event


def test_a_test_ping_reports_an_endpoint_that_fails_or_never_answers(
    db, client, tmp_path, monkeypatch
):
    use_config(
        monkeypatch,
        tmp_path,
        webhooks=[{"url": "https://hooks.example.com/in"}, {"url": "https://down.example.com/in"}],
    )
    monkeypatch.setenv("SELLBIRD_WEBHOOK_SECRET", SECRET)

    def answer(request):
        if request.url.host == "down.example.com":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(500)

    seen = _hooks(monkeypatch, answer)

    results = client.post("/api/events/test", json={}).json()["results"]

    assert results == [
        {"host": "hooks.example.com", "ok": False, "detail": "answered 500"},
        {"host": "down.example.com", "ok": False, "detail": "no answer (ConnectError)"},
    ]
    assert len(seen) == 2


def test_the_agent_can_read_events_but_not_send_a_test(db, client, agent, tmp_path, monkeypatch):
    use_config(monkeypatch, tmp_path, webhooks=[{"url": "https://hooks.example.com/in"}])
    monkeypatch.setenv("SELLBIRD_WEBHOOK_SECRET", SECRET)
    seen = _hooks(monkeypatch, lambda request: httpx.Response(200))

    r = agent.post("/api/events/test", json={})
    assert r.status_code == 403 and r.json()["error"] == "user_only"
    assert seen == []

    shown = agent.get("/api/events")
    assert shown.status_code == 200 and SECRET not in shown.text
    body = shown.json()
    assert body["signature_header"] == "Sellbird-Signature"
    assert body["types"] == list(events.EVENT_TYPES)
    (endpoint,) = body["endpoints"]
    assert endpoint["host"] == "hooks.example.com" and endpoint["problem"] == ""
    assert endpoint["secret_env"] == "SELLBIRD_WEBHOOK_SECRET"
    assert agent_calls(db) == [("POST", "/api/events/test", 403), ("GET", "/api/events", 200)]


# ── GET /api/email-records ──


def _dns(monkeypatch, txt):
    monkeypatch.setattr(d, "_txt", lambda name: txt.get(name, []))
    monkeypatch.setattr(
        d,
        "_resolve",
        lambda name, rtype: (
            [SimpleNamespace(preference=10, exchange="mx.example.com.")] if rtype == "MX" else []
        ),
    )


def _mailbox(db, n, address, state="active"):
    execute(
        db,
        "INSERT INTO mailboxes (id, address, provider, connection, state) "
        "VALUES (?, ?, 'smtp', 'smtp', ?)",
        (f"mb{n}", address, state),
    )


GOOD_RECORDS = {
    "sender.example.com": ["v=spf1 include:_spf.google.com ~all"],
    "_dmarc.sender.example.com": ["v=DMARC1; p=quarantine"],
    "google._domainkey.sender.example.com": ["v=DKIM1; k=rsa; p=MIGf"],
}


def test_email_records_checks_your_address_and_each_live_inbox_once(
    db, client, agent, tmp_path, monkeypatch
):
    use_config(monkeypatch, tmp_path, persona={"email": "pat@sender.example.com"})
    _mailbox(db, 1, "ops@sender.example.com")  # same domain: checked once
    _mailbox(db, 2, "sam@second.example.com")
    _mailbox(db, 3, "old@retired.example.com", state="retired")
    _dns(monkeypatch, GOOD_RECORDS)
    before = snapshot(db)

    r = client.get("/api/email-records").json()

    assert r["config_file"] == "sellbird.yaml"
    assert [(x["domain"], x["state"]) for x in r["domains"]] == [
        ("sender.example.com", "ok"),
        ("second.example.com", "fail"),
    ]
    assert [c["name"] for c in r["domains"][0]["checks"]] == ["MX", "SPF", "DKIM", "DMARC"]
    assert all(c["fix"] == "" for c in r["domains"][0]["checks"])
    assert all(c["fix"] for c in r["domains"][1]["checks"] if c["status"] == d.FAIL)

    one_domain = agent.get("/api/email-records?domain=Second.Example.com.")
    assert [x["domain"] for x in one_domain.json()["domains"]] == ["second.example.com"]
    assert ("GET", "/api/email-records", 200) in agent_calls(db)
    assert snapshot(db) == before  # read only


@pytest.mark.parametrize(
    "domain", ["not a domain", "example", "-bad.example.com", "a..example.com"]
)
def test_email_records_refuses_something_that_isnt_a_domain(db, client, monkeypatch, domain):
    looked_up = []
    monkeypatch.setattr(d, "_txt", lambda name: looked_up.append(name) or [])
    monkeypatch.setattr(d, "_resolve", lambda name, rtype: looked_up.append(name) or [])

    r = client.get("/api/email-records", params={"domain": domain})

    assert r.status_code == 400 and looked_up == []


def test_email_records_checks_at_most_ten_domains(db, client, tmp_path, monkeypatch):
    use_config(monkeypatch, tmp_path, persona={"email": "pat@sender.example.com"})
    for n in range(12):
        _mailbox(db, n, f"box{n}@d{n}.example.com")
    _dns(monkeypatch, {})

    domains = [x["domain"] for x in client.get("/api/email-records").json()["domains"]]

    assert len(domains) == dash.EMAIL_RECORD_DOMAINS_MAX == 10
    assert domains[0] == "sender.example.com"


# ── GET /api/instance ──


def test_the_instance_id_needs_no_sign_in_and_is_never_a_key(db, client, agent):
    with browser() as http:
        r = http.get("/api/instance")
        assert http.post("/api/instance", json={}).status_code == 401
    assert r.status_code == 200 and r.json() == {"instance": dash.INSTANCE_ID}
    assert dash.token_store.get() not in r.text
    assert dash.agent_token_store.get() not in r.text
    assert agent_calls(db) == []
