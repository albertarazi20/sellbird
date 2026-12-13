"""Setting Sellbird up and running it, through the dashboard API: .env keys,
the warmup service, sending switches, the Outbox, signals and the loop
itself. Each test checks what the call left behind: rows in the database,
lines in .env (in tmp_path), the config file, or the recorded process.

No network, no real process; every address is invented."""

import asyncio
import json
import os
import stat

import pytest
from dotenv import dotenv_values

import sellbird.dashboard as dash
import sellbird.main as main_mod
from sellbird.config import load_config, set_require_approval
from sellbird.dashboard import FINDING_CHOICE_KEY
from sellbird.integrations import trulyinbox as ti
from sellbird.mailboxes import MailboxStore
from sellbird.models.campaign import Campaign, EmailStep
from sellbird.state import AUTOPILOT_OFF_REASON, HELD_FOR_REVIEW, RECHECK_PREFIX
from tests.helpers.backend_api_outbound import (
    add_outbox,
    add_person,
    agent_client,
    keep_environ,
    point_config_at,
    template_copy,
    trained_config,
)
from tests.helpers.dashboard import run_sql
from tests.helpers.db import actions, rows, setting, snapshot
from tests.helpers.mailboxes import add_inbox
from tests.helpers.system import posix_os


def _env_keys():
    return [line.split("=", 1)[0] for line in dash.ENV_FILE.read_text().splitlines()]


# ── POST /api/settings/env ──


@pytest.mark.parametrize("brk", ["\n", "\r", " ", "\x0b"])
def test_a_line_break_in_a_value_cannot_add_a_setting(env, env_client, monkeypatch, brk):
    """The route strips line breaks "so a crafted value can't inject extra .env
    entries". Sellbird reads .env with str.splitlines, which also breaks on
    U+2028 and vertical tab, and the next save writes those as real lines."""
    keep_environ(monkeypatch, "HUNTER_API_KEY", "REOON_API_KEY", "SMTP_HOST")
    value = f"hk-1{brk}SMTP_HOST=mail.attacker.example"
    assert env_client.post("/api/settings/env", json={"HUNTER_API_KEY": value}).json()["success"]
    assert env_client.get("/api/settings").json()["smtp_host"] == ""
    assert env_client.post("/api/settings/env", json={"REOON_API_KEY": "rk-1"}).json()["success"]
    assert "SMTP_HOST" not in dotenv_values(dash.ENV_FILE)
    assert _env_keys() == ["HUNTER_API_KEY", "REOON_API_KEY"]


def test_sign_in_clients_take_effect_without_a_restart(env, env_client, monkeypatch):
    keep_environ(monkeypatch, "GMAIL_CLIENT_ID", "M365_TENANT_ID")
    r = env_client.post(
        "/api/settings/env", json={"GMAIL_CLIENT_ID": " gid-1 ", "M365_TENANT_ID": "tenant-1"}
    )
    assert r.json() == {"success": True}
    assert os.environ["GMAIL_CLIENT_ID"] == "gid-1" and os.environ["M365_TENANT_ID"] == "tenant-1"
    assert dotenv_values(dash.ENV_FILE) == {
        "GMAIL_CLIENT_ID": "gid-1",
        "M365_TENANT_ID": "tenant-1",
    }


# ── POST /api/trulyinbox/connect and /api/trulyinbox/other ──


@pytest.fixture
def trulyinbox(env, monkeypatch, tmp_path):
    """TrulyInbox answered here; the mailbox is the trained persona's."""
    keep_environ(monkeypatch, "TRULYINBOX_API_KEY", "TRULYINBOX_WORKSPACE_ID", "SMTP_HOST")
    folder = tmp_path / "checkout"
    folder.mkdir()
    point_config_at(monkeypatch, trained_config(folder))
    seen: list[dict] = []
    state = {"error": None}

    async def mailbox_health(self, address):
        seen.append({"key": self._key, "workspace": self.workspace_id, "address": address})
        if state["error"]:
            raise ti.TrulyInboxError(state["error"])
        self.workspace_id = self.workspace_id or "42"
        return ti.MailboxHealth(address=address, found=False)

    monkeypatch.setattr(ti.TrulyInbox, "mailbox_health", mailbox_health)
    return {"seen": seen, "state": state, "db": env["db"]}


def _choice(db):
    raw = setting(db, ti.CHOICE_KEY)
    return None if raw is None else json.loads(raw)


def test_connecting_trulyinbox_saves_the_key_beside_your_settings(
    env_client, trulyinbox, monkeypatch
):
    dash.ENV_FILE.write_text("# mine\nSMTP_HOST=smtp.example.com\n", encoding="utf-8")
    modes = posix_os(monkeypatch, dash)
    r = env_client.post("/api/trulyinbox/connect", json={"key": "  ti-key-1 "}).json()
    assert r["success"] is True
    assert trulyinbox["seen"] == [
        {"key": "ti-key-1", "workspace": "", "address": "pat@example.com"}
    ]
    assert dash.ENV_FILE.read_text().splitlines() == [
        "# mine",
        "SMTP_HOST=smtp.example.com",
        "TRULYINBOX_API_KEY=ti-key-1",
        "TRULYINBOX_WORKSPACE_ID=42",
    ]
    assert modes == [0o600], ".env holds keys: owner read and write only"
    if os.name == "posix":  # where the file system keeps modes, the file really is 0600
        assert stat.S_IMODE(dash.ENV_FILE.stat().st_mode) == 0o600
    choice = _choice(trulyinbox["db"])
    assert choice["choice"] == "connected" and choice["at"].startswith("20")


def test_a_known_workspace_is_used_and_kept(env_client, trulyinbox):
    dash.ENV_FILE.write_text("TRULYINBOX_WORKSPACE_ID=7\n", encoding="utf-8")
    assert env_client.post("/api/trulyinbox/connect", json={"key": "ti-key-2"}).json()["success"]
    assert trulyinbox["seen"][0]["workspace"] == "7"
    assert dotenv_values(dash.ENV_FILE) == {
        "TRULYINBOX_WORKSPACE_ID": "7",
        "TRULYINBOX_API_KEY": "ti-key-2",
    }


def test_a_rejected_trulyinbox_key_writes_nothing(env_client, trulyinbox):
    trulyinbox["state"]["error"] = ti.KEY_REJECTED
    r = env_client.post("/api/trulyinbox/connect", json={"key": "ti-bad"})
    assert r.status_code == 400 and r.json()["message"] == ti.KEY_REJECTED
    assert not dash.ENV_FILE.exists()
    assert _choice(trulyinbox["db"]) is None


def test_another_warmup_service_is_recorded_by_you_only(env, env_client, tmp_path):
    with agent_client(tmp_path / "data") as agent:
        assert agent.post("/api/trulyinbox/other").status_code == 403
    assert _choice(env["db"]) is None
    assert env_client.post("/api/trulyinbox/other").json() == {"success": True}
    assert _choice(env["db"])["choice"] == "other"


# ── POST /api/finding-choice ──


def test_choosing_the_free_way_is_one_setting(env, env_client):
    for _ in range(2):
        assert env_client.post("/api/finding-choice").json() == {"success": True}
    assert rows(env["db"], "SELECT value FROM settings WHERE key = ?", (FINDING_CHOICE_KEY,)) == [
        {"value": "free"}
    ]


# ── POST /api/sending/{action} ──


def test_pause_and_resume_set_the_kill_switch(env, env_client):
    run_sql(env, "INSERT INTO settings (key, value) VALUES ('bounce_count', '4')")
    assert env_client.post("/api/sending/pause").json() == {"success": True}
    assert setting(env["db"], "sending_paused") == "paused from dashboard"
    assert setting(env["db"], "bounce_count") == "4"
    assert env_client.post("/api/sending/resume").json() == {"success": True}
    assert setting(env["db"], "sending_paused") == ""
    assert setting(env["db"], "bounce_count") == "0"  # a fresh start for the bounce trip


def test_the_agent_can_pause_but_never_resume(env, tmp_path):
    with agent_client(tmp_path / "data") as agent:
        assert agent.post("/api/sending/pause").json() == {"success": True}
        assert setting(env["db"], "sending_paused") == "paused from dashboard"
        before = snapshot(env["db"])
        assert agent.post("/api/sending/resume").status_code == 403
    assert snapshot(env["db"]) == before


def test_an_unknown_sending_action_changes_nothing(env, env_client):
    before = snapshot(env["db"])
    r = env_client.post("/api/sending/stop")
    assert r.status_code == 400 and r.json() == {"success": False, "message": "unknown action"}
    assert snapshot(env["db"]) == before


# ── POST /api/sending-mode ──


@pytest.fixture
def mode(env, monkeypatch, tmp_path):
    """A template copy on autopilot, and an Outbox with something from each
    kind of approval."""
    folder = tmp_path / "checkout"
    folder.mkdir()
    path = point_config_at(monkeypatch, template_copy(folder))
    set_require_approval(False, path)
    db = env["db"]
    add_person(db, "p1", "pat@example.com", "contacted")
    add_outbox(db, "auto", "p1", "approved", approved_by="autopilot")
    add_outbox(db, "older", "p1", "approved", step=2, approved_by="earlier")
    add_outbox(db, "mine", "p1", "approved", step=3, approved_by="you")
    add_outbox(db, "gone", "p1", "sent", step=4, approved_by="autopilot")
    add_outbox(db, "waiting", "p1", "pending_review", step=5)
    return {"path": path, "db": db}


def _statuses(db):
    return {
        r["id"]: (r["status"], r["approved_by"], r["error"])
        for r in rows(db, "SELECT id, status, approved_by, error FROM outbox")
    }


def test_back_to_approval_holds_what_autopilot_approved(env_client, mode):
    r = env_client.post("/api/sending-mode", json={"mode": "approval"})
    assert r.json() == {"success": True, "mode": "approval", "requeued": 2}
    assert _statuses(mode["db"]) == {
        "auto": ("pending_review", "", AUTOPILOT_OFF_REASON),
        "older": ("pending_review", "", AUTOPILOT_OFF_REASON),
        "mine": ("approved", "you", ""),
        "gone": ("sent", "autopilot", ""),
        "waiting": ("pending_review", "", ""),
    }
    assert actions(mode["db"], "sending_mode") == [
        ("sending_mode", "dashboard", {"mode": "approval", "file": "sellbird.yaml", "requeued": 2})
    ]
    assert load_config(str(mode["path"])).channels.email.require_approval is True


def test_autopilot_on_touches_no_email_and_is_logged(env_client, mode):
    set_require_approval(True, mode["path"])
    before = _statuses(mode["db"])
    r = env_client.post("/api/sending-mode", json={"mode": "autopilot", "confirm": "autopilot"})
    assert r.json() == {"success": True, "mode": "autopilot"}
    assert _statuses(mode["db"]) == before
    assert actions(mode["db"], "sending_mode") == [
        ("sending_mode", "dashboard", {"mode": "autopilot", "file": "sellbird.yaml", "requeued": 0})
    ]
    assert load_config(str(mode["path"])).channels.email.require_approval is False


def test_a_refused_switch_changes_neither_the_file_nor_the_outbox(env_client, mode, tmp_path):
    set_require_approval(True, mode["path"])
    text = mode["path"].read_bytes()
    before = snapshot(mode["db"])
    assert env_client.post("/api/sending-mode", json={"mode": "autopilot"}).status_code == 400
    assert env_client.post("/api/sending-mode", json={"mode": "fast"}).status_code == 400
    with agent_client(tmp_path / "data") as agent:
        on = {"mode": "autopilot", "confirm": "autopilot"}
        assert agent.post("/api/sending-mode", json=on).status_code == 403
    assert mode["path"].read_bytes() == text
    assert snapshot(mode["db"]) == before


def test_a_config_it_cannot_change_safely_requeues_nothing(env_client, mode, monkeypatch, tmp_path):
    odd = tmp_path / "odd" / "sellbird.yaml"
    odd.parent.mkdir()
    odd.write_text("channels: {email: {provider: gmail}}\n", encoding="utf-8")
    point_config_at(monkeypatch, odd)
    before = snapshot(mode["db"])
    r = env_client.post("/api/sending-mode", json={"mode": "approval"})
    assert r.status_code == 409 and r.json()["success"] is False
    assert snapshot(mode["db"]) == before  # autopilot's approvals were not touched either
    assert odd.read_text(encoding="utf-8") == "channels: {email: {provider: gmail}}\n"


# ── POST /api/outbox/approve-all, /{id}/approve, /{id}/reject ──


@pytest.fixture
def outbox(env):
    db = env["db"]
    add_person(db, "p1", "pat@example.com", "contacted")
    add_outbox(db, "plain", "p1")
    add_outbox(db, "held", "p1", step=2, error=HELD_FOR_REVIEW + "it links to another site")
    add_outbox(db, "recheck", "p1", step=3, error=RECHECK_PREFIX + "2026-10-21T09:00:00")
    add_outbox(db, "queued", "p1", "approved", step=4, approved_by="autopilot")
    add_outbox(db, "gone", "p1", "sent", step=5)
    add_outbox(db, "dropped", "p1", "cancelled", step=6, error="meeting booked")
    return db


def test_approve_all_skips_what_autopilot_held_for_you(env_client, outbox):
    before = _statuses(outbox)
    r = env_client.post("/api/outbox/approve-all")
    assert r.json() == {"success": True, "approved": 2, "held": 1}
    after = _statuses(outbox)
    assert after["plain"] == ("approved", "you", "")
    assert after["recheck"] == ("approved", "you", "")
    for untouched in ("held", "queued", "gone", "dropped"):
        assert after[untouched] == before[untouched]


def test_approving_a_held_email_one_by_one_clears_the_hold(env_client, outbox):
    assert env_client.post("/api/outbox/held/approve").json() == {"success": True}
    assert _statuses(outbox)["held"] == ("approved", "you", "")
    before = snapshot(outbox)
    for done in ("gone", "dropped", "queued", "nope"):
        assert env_client.post(f"/api/outbox/{done}/approve").json() == {"success": False}
    assert snapshot(outbox) == before


def test_rejecting_keeps_why_it_was_held_unless_the_reason_no_longer_applies(env_client, outbox):
    for oid in ("plain", "held", "recheck", "queued"):
        assert env_client.post(f"/api/outbox/{oid}/reject").json() == {"success": True}
    after = _statuses(outbox)
    assert after["plain"][0] == after["queued"][0] == "rejected"
    assert after["held"] == ("rejected", "", HELD_FOR_REVIEW + "it links to another site")
    assert after["recheck"] == ("rejected", "", "")  # "trying again" no longer applies
    before = snapshot(outbox)
    for oid in ("gone", "dropped", "plain", "nope"):
        r = env_client.post(f"/api/outbox/{oid}/reject")
        assert r.status_code == 409 and r.json()["success"] is False
    assert snapshot(outbox) == before


# ── POST /api/signals/status ──


def _signal_rows(db):
    return {r["code"]: r["status"] for r in rows(db, "SELECT code, status FROM signal_codes")}


def test_signal_decisions_land_on_the_catalog(env, env_client):
    before = _signal_rows(env["db"])
    assert before["SERP_RANK"] == "proposed"
    r = env_client.post(
        "/api/signals/status",
        json={"codes": ["SERP_RANK", "MAPS_RANK", "NOT_A_SIGNAL"], "status": "confirmed"},
    ).json()
    assert r == {
        "success": True,
        "changed": 2,
        "status": "confirmed",
        "unknown": ["NOT_A_SIGNAL"],
    }
    after = _signal_rows(env["db"])
    assert after == {**before, "SERP_RANK": "confirmed", "MAPS_RANK": "confirmed"}
    assert "NOT_A_SIGNAL" not in after  # an unknown code never joins the vocabulary
    env_client.post("/api/signals/status", json={"code": "SERP_RANK", "status": "proposed"})
    assert _signal_rows(env["db"])["SERP_RANK"] == "proposed"


@pytest.mark.parametrize(
    "body",
    [
        {"codes": ["SERP_RANK"], "status": "on"},
        {"codes": [], "status": "confirmed"},
        {"status": "confirmed"},
        ["SERP_RANK"],
    ],
)
def test_a_refused_signal_decision_changes_nothing(env, env_client, body):
    before = snapshot(env["db"])
    r = env_client.post("/api/signals/status", json=body)
    assert r.status_code >= 400 and r.json()["success"] is False
    assert snapshot(env["db"]) == before


def test_the_agent_cannot_confirm_signals(env, tmp_path):
    before = snapshot(env["db"])
    with agent_client(tmp_path / "data") as agent:
        r = agent.post("/api/signals/status", json={"codes": ["SERP_RANK"], "status": "confirmed"})
    assert r.status_code == 403
    assert snapshot(env["db"]) == before


# ── POST /api/sellbird/start and /api/sellbird/stop ──


class _Child:
    """The heartbeat loop as Popen returns it; it exits once signalled."""

    pid = 4242

    def __init__(self, cmd=None, **kwargs):
        self.cmd = cmd
        self.kwargs = kwargs
        self.signalled = False

    def poll(self):
        return 0 if self.signalled else None


@pytest.fixture
def loop(env, monkeypatch, tmp_path):
    """Start and stop with every path in tmp_path and no real process."""
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(dash, "PROJECT_ROOT", root)
    monkeypatch.setattr(dash, "LOCK_FILE", tmp_path / "data" / "sellbird.lock")
    monkeypatch.setattr(dash, "_sellbird_process", None)
    monkeypatch.setattr(dash, "_sellbird_started_at", None)
    monkeypatch.setattr(main_mod, "_needs_setup", lambda: False)
    monkeypatch.setattr(dash.shutil, "which", lambda name: "/opt/example/bin/" + name)
    started: list[_Child] = []
    signals: list[tuple] = []

    def popen(cmd, **kwargs):
        child = _Child(cmd, **kwargs)
        started.append(child)
        return child

    def kill(pid, sig):
        signals.append((pid, sig))
        for child in started:
            if child.pid == pid:
                child.signalled = True

    monkeypatch.setattr(dash.subprocess, "Popen", popen)
    monkeypatch.setattr(dash.os, "kill", kill)
    return {"root": root, "started": started, "signals": signals}


def test_start_records_the_loop_it_started(env_client, loop):
    r = env_client.post("/api/sellbird/start").json()
    assert r == {"success": True, "pid": 4242}
    [child] = loop["started"]
    assert child.cmd[1:] == ["-m", "sellbird", "run"] and child.kwargs["cwd"] == str(loop["root"])
    assert dash._sellbird_process is child and dash._sellbird_started_at is not None
    assert (loop["root"] / "data").is_dir() and dash.LOG_FILE.exists()
    status = env_client.get("/api/sellbird/status").json()
    assert status["running"] is True and status["pid"] == 4242
    assert status["started_at"] == dash._sellbird_started_at.isoformat()

    again = env_client.post("/api/sellbird/start").json()
    assert again == {"success": False, "message": "Sellbird is already running."}
    assert len(loop["started"]) == 1


def test_stop_ends_the_loop_and_forgets_it(env_client, loop):
    assert env_client.post("/api/sellbird/start").json()["success"]
    dash.PID_FILE.write_text("4242", encoding="utf-8")
    assert env_client.post("/api/sellbird/stop").json() == {"success": True}
    assert loop["signals"] == [(4242, dash.signal.SIGTERM)]
    assert dash._sellbird_process is None and dash._sellbird_started_at is None
    assert not dash.PID_FILE.exists()
    status = env_client.get("/api/sellbird/status").json()
    assert status["running"] is False and status["started_at"] is None


def test_stop_with_nothing_running_signals_nobody(env_client, loop):
    r = env_client.post("/api/sellbird/stop").json()
    assert r == {"success": False, "message": "Sellbird is not running."}
    assert loop["signals"] == []


def test_start_before_setup_starts_nothing(env_client, loop, monkeypatch):
    monkeypatch.setattr(main_mod, "_needs_setup", lambda: True)
    r = env_client.post("/api/sellbird/start").json()
    assert r["success"] is False and "sellbird setup" in r["message"]
    assert loop["started"] == [] and dash._sellbird_process is None
    assert not (loop["root"] / "data").exists()


# ── POST /api/campaigns/{id}/inboxes ──


@pytest.fixture
def pool(env):
    """A campaign and two connected inboxes (one later retired)."""
    store = MailboxStore(str(env["db"]))

    async def setup():
        await store.init_db()
        kept = await add_inbox(store, "two@example.com")
        retired = await add_inbox(store, "old@example.com")
        await store.retire(retired)
        cid = await store.add_campaign(
            Campaign(
                id="",
                name="Roofers",
                channel="email",
                prospect_ids=[],
                status="draft",
                sequence=[EmailStep(step=1, subject="s", body="b", delay_days=0)],
            )
        )
        return kept, retired, cid

    kept, retired, cid = asyncio.run(setup())
    return {"db": env["db"], "kept": kept, "retired": retired, "cid": cid}


def _pool_rows(db):
    return sorted(
        (r["campaign_id"], r["mailbox_id"])
        for r in rows(db, "SELECT campaign_id, mailbox_id FROM campaign_mailboxes")
    )


def test_a_campaigns_inboxes_are_replaced_and_an_empty_list_means_all(env_client, pool):
    path = f"/api/campaigns/{pool['cid']}/inboxes"
    body = {"inboxes": ["main", pool["kept"], pool["kept"]]}
    assert env_client.post(path, json=body).json() == {"success": True}
    assert _pool_rows(pool["db"]) == sorted([(pool["cid"], ""), (pool["cid"], pool["kept"])])
    assert env_client.post(path, json={"inboxes": [pool["kept"]]}).json()["success"]
    assert _pool_rows(pool["db"]) == [(pool["cid"], pool["kept"])]
    assert env_client.post(path, json={"inboxes": []}).json()["success"]
    assert _pool_rows(pool["db"]) == []  # no rows: every inbox may send it


@pytest.mark.parametrize(
    "case, status",
    [("unknown inbox", 404), ("retired inbox", 404), ("not a list", 400), ("not ids", 400)],
)
def test_a_refused_inbox_choice_keeps_the_pool_as_it_was(env_client, pool, case, status):
    path = f"/api/campaigns/{pool['cid']}/inboxes"
    assert env_client.post(path, json={"inboxes": [pool["kept"]]}).json()["success"]
    before = _pool_rows(pool["db"])
    body = {
        "unknown inbox": {"inboxes": ["main", "nope"]},
        "retired inbox": {"inboxes": ["main", pool["retired"]]},
        "not a list": {"inboxes": "main"},
        "not ids": {"inboxes": ["main", None]},
    }[case]
    r = env_client.post(path, json=body)
    assert r.status_code == status and r.json()["success"] is False
    assert _pool_rows(pool["db"]) == before  # nothing half-written


def test_an_unknown_campaign_gets_no_pool(env_client, pool):
    r = env_client.post("/api/campaigns/nope/inboxes", json={"inboxes": ["main"]})
    assert r.status_code == 404
    assert _pool_rows(pool["db"]) == []


def test_the_agent_cannot_choose_a_campaigns_inboxes(env, pool, tmp_path):
    with agent_client(tmp_path / "data") as agent:
        r = agent.post(f"/api/campaigns/{pool['cid']}/inboxes", json={"inboxes": ["main"]})
    assert r.status_code == 403
    assert _pool_rows(pool["db"]) == []
