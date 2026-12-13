"""The dashboard's Inboxes routes (sellbird/inbox_routes.py), each checked
against what it wrote: the mailbox rows, the campaigns' inbox pools, the
actions log, the agent's call log and the keychain (an in-memory one here).

No browser sign-in opens and no mail server is reached: ``_sign_in`` is stood
in for in every test, and so is the check that runs right after an inbox is
connected. ``POST /api/inboxes/{id}/test`` runs the real check, against fake
inboxes. Every name and address is made up."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import keyring.errors
import pytest
from fastapi.testclient import TestClient

import sellbird.dashboard as dash
from sellbird import extensions, inbox_routes, mailboxes
from sellbird.mailboxes import MAIN, MailboxStore, oauth_ref, smtp_ref
from sellbird.models.campaign import Campaign, EmailStep
from sellbird.secrets import SERVICE, MemorySecretBackend, SecretStore
from tests.helpers.backend_api_inbound import ORIGIN, agent_calls, isolate, run
from tests.helpers.db import actions, count, execute, one, rows, snapshot
from tests.helpers.mailboxes import add_inbox
from tests.helpers.system import hold_now

TWO = "two@side.example"
THREE = "three@side.example"
NEW = "desk@roofing.example"
YOURS = "pat@sellbird.example"  # the main mailbox: the persona's address
PASSWORD = "correct-horse-battery-staple"
TOKEN = {
    "refresh_token": "rt-example-refresh",
    "access_token": "at-example-access",
    "expires_at": 1,
}
SMTP = {
    "address": "  Desk@Roofing.example ",
    "name": " Front Desk ",
    "smtp_host": " smtp.roofing.example ",
    "imap_host": "imap.roofing.example",
    "smtp_port": 465,
    "password": PASSWORD,
}
STATUS = "/api/inboxes/connect/status"
IDLE = {"state": "idle", "kind": "", "address": "", "message": ""}
TODAY = date(2026, 12, 13)  # the inbox module's day, held by the held_day fixture
FUTURE = (TODAY + timedelta(days=5)).isoformat()

NOT_CONNECTED = "No connected inbox with that id."
CAP_RULE = "A cap is a whole number from 1 to 500, or null for the default."
NAME_RULE = 'A name is up to 100 characters, on one line, without < > or ".'
PASSWORD_PLEASE = "Enter the inbox's SMTP password (or app password)."
HOST_PLEASE = "Enter the SMTP server's host name."
PORT_RULE = "A port is a whole number from 1 to 65535."
ADDRESS_PLEASE = "Enter the inbox's full email address."
NOT_FINISHED = "The sign-in didn't finish, or you signed in as a different address."
LOCKED = "Your system keychain is locked or refused the request. Unlock it and try again."
BROWSER_ONLY = (
    "The main mailbox signs in with a browser only for Gmail or Microsoft 365. "
    "Set channels.email.provider in sellbird.yaml."
)


# ── Config, .env, keychain and sign-in, all this test's own ──


def settings(provider: str) -> SimpleNamespace:
    """Just what the inbox routes read from sellbird.yaml."""
    email = SimpleNamespace(
        enabled=True,
        provider=provider,
        max_daily_sends=50,
        per_inbox_daily_cap=30,
        require_approval=True,
    )
    return SimpleNamespace(
        persona=SimpleNamespace(name="Pat Example", email="Pat@Sellbird.example"),
        channels=SimpleNamespace(email=email),
    )


class Env:
    """A .env with no mail credentials and no sign-in client."""

    instantly_api_key = ""


class GoogleEnv(Env):
    gmail_client_id = "123456789-abc123.apps.googleusercontent.com"
    gmail_client_secret = "example-client-secret"


class MicrosoftEnv(Env):
    m365_client_id = "1b2c3d4e-5f60-7182-93a4-b5c6d7e8f901"
    m365_tenant_id = "common"


class BothEnv(GoogleEnv, MicrosoftEnv):
    pass


class NotAGuidEnv(Env):
    m365_client_id = "paste-your-id-here"


def use(monkeypatch, provider: str = "smtp", env: type = Env) -> None:
    """The config and .env every inbox route reads, for this test."""
    config = settings(provider)
    monkeypatch.setattr(inbox_routes, "_config_env", lambda: (config, env()))


class Keychain(MemorySecretBackend):
    """The system keychain, in memory. ``written`` is every secret saved, by ref."""

    def __init__(self) -> None:
        super().__init__()
        self.written: dict[str, str] = {}

    def set_password(self, service: str, ref: str, value: str) -> None:
        assert service == SERVICE
        super().set_password(service, ref, value)
        self.written[ref] = value


class LockedKeychain(Keychain):
    """A keychain that refuses every write, as a locked one does."""

    def set_password(self, service: str, ref: str, value: str) -> None:
        raise keyring.errors.KeyringError("locked")


class SignIn:
    """The browser sign-in, stood in for. Each call is recorded; after
    ``hold()`` a sign-in stays open until ``finish`` is set. With ``error``
    set, the sign-in fails with it."""

    def __init__(self) -> None:
        self.result: dict | None = None
        self.error: Exception | None = None
        self.calls: list[tuple[str, str, bool]] = []
        self.finish = threading.Event()
        self.finish.set()

    def hold(self) -> None:
        self.finish.clear()

    def __call__(self, kind: str, address: str, env, main: bool = False) -> dict | None:
        self.calls.append((kind, address, main))
        self.finish.wait(timeout=10)
        if self.error is not None:
            raise self.error
        return self.result


class Check:
    """The check run right after an inbox connects, stood in for (the real
    one signs in to the mail server). Records the row it was handed."""

    def __init__(self) -> None:
        self.rows: list[dict | None] = []

    async def __call__(self, row, config, env, secrets) -> tuple[bool, str]:
        self.rows.append(row)
        return True, "Signed in."


class Unreachable:
    """An inbox whose server fails the check with an error naming its password."""

    def is_configured(self) -> bool:
        return True

    async def test_connection(self) -> tuple[bool, str]:
        raise RuntimeError(f"535 login refused for {NEW} with password {PASSWORD}")


@dataclass
class TwoInboxes:
    db: Path
    two: str  # two@side.example, named "Side Desk"
    three: str  # three@side.example, with no name of its own
    campaign: str  # its pool: the main mailbox and both inboxes
    keychain: Keychain
    sign_in: SignIn


@pytest.fixture
def inboxes(client, agent, boxes, tmp_path, monkeypatch) -> TwoInboxes:
    """Two extra inboxes (fake connections) in one campaign's pool, with the
    config, .env, keychain, sign-in and sign-in job all this test's own."""
    isolate(monkeypatch, tmp_path)
    use(monkeypatch)
    keychain = Keychain()
    secrets = SecretStore(backend=keychain)
    monkeypatch.setattr(inbox_routes, "_secrets", lambda: secrets)
    # The list builds each inbox's connection with a SecretStore of its own.
    monkeypatch.setattr(mailboxes, "SecretStore", lambda: secrets)
    monkeypatch.setattr(inbox_routes, "_connect_job", {"state": "idle"})
    monkeypatch.setattr(inbox_routes, "_connect_task", None)
    sign_in = SignIn()
    monkeypatch.setattr(inbox_routes, "_sign_in", sign_in)
    store = MailboxStore(str(client.db_path))

    async def setup() -> tuple[str, str, str]:
        await store.init_db()
        two = await add_inbox(store, TWO, display_name="Side Desk")
        three = await add_inbox(store, THREE)
        campaign = await store.add_campaign(
            Campaign(
                id="",
                name="Roofers in Springfield",
                sequence=[EmailStep(step=1, subject="Your roof", body="Hi {first_name}")],
            )
        )
        await store.set_campaign_pool(campaign, [MAIN, two, three])
        return two, three, campaign

    two, three, campaign = run(setup())
    return TwoInboxes(client.db_path, two, three, campaign, keychain, sign_in)


@pytest.fixture
def held_day(monkeypatch) -> date:
    """The inbox module's clock held at noon UTC on TODAY, so FUTURE and a
    warmup start counted back from TODAY mean the same day to the code."""
    hold_now(monkeypatch, mailboxes, datetime(2026, 12, 13, 12, 0, tzinfo=UTC))
    return TODAY


@pytest.fixture
def check(monkeypatch) -> Check:
    """The check after connecting, stood in for: the real one would reach the mail server."""
    stand_in = Check()
    monkeypatch.setattr(inbox_routes, "_test", stand_in)
    return stand_in


# ── Reading it back ──


def mailbox(db, mailbox_id: str) -> dict:
    return one(db, "SELECT * FROM mailboxes WHERE id = ?", (mailbox_id,))


def pool(db, campaign_id: str) -> set[str]:
    return {
        r["mailbox_id"]
        for r in rows(
            db, "SELECT mailbox_id FROM campaign_mailboxes WHERE campaign_id = ?", (campaign_id,)
        )
    }


def listed(client) -> dict[str, dict]:
    """GET /api/inboxes: each inbox, by the id the page uses."""
    r = client.get("/api/inboxes")
    assert r.status_code == 200, r.text
    return {i["id"]: i for i in r.json()["inboxes"]}


def everything_in(db) -> str:
    """The whole database as SQL text, to show a secret is nowhere in it."""
    with closing(sqlite3.connect(db)) as conn:
        return "\n".join(conn.iterdump())


def as_you(client) -> httpx.AsyncClient:
    """The dashboard on this test's own event loop, signed in as you, so a
    sign-in it starts in the background can be awaited here."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=dash.app),
        base_url=ORIGIN,
        headers={"Authorization": client.headers["Authorization"]},
    )


async def start_and_finish(
    client, path: str, body: dict | None = None
) -> tuple[httpx.Response, dict]:
    """POST a sign-in as you, wait for its background job, and return the
    POST's answer and the job's status afterwards."""
    async with as_you(client) as http:
        started = await http.post(path, json=body)
        if inbox_routes._connect_task is not None:
            await inbox_routes._connect_task
        return started, (await http.get(STATUS)).json()


# ── GET /api/inboxes ──


def test_the_list_shows_each_inbox_as_stored_and_no_secret(inboxes, client, agent):
    db = inboxes.db
    execute(
        db, "UPDATE mailboxes SET paused_reason = 'bounces rising' WHERE id = ?", (inboxes.two,)
    )
    execute(
        db,
        "UPDATE mailboxes SET cap_override = 25, warmup_started_at = '2026-11-02' WHERE id = ?",
        (inboxes.three,),
    )
    run(
        MailboxStore(str(db)).add_mailbox(
            mailbox_id="desk-smtp",
            address=NEW,
            provider="smtp",
            connection="smtp",
            credential_ref=smtp_ref("desk-smtp"),
            settings={"host": "smtp.roofing.example", "username": NEW, "port": 587},
        )
    )
    SecretStore(backend=inboxes.keychain).set(smtp_ref("desk-smtp"), PASSWORD)
    before = snapshot(db)

    r = client.get("/api/inboxes")
    by_agent = agent.get("/api/inboxes")

    assert r.status_code == by_agent.status_code == 200
    data = r.json()
    by_id = {i["id"]: i for i in data["inboxes"]}
    assert set(by_id) == {"main", inboxes.two, inboxes.three, "desk-smtp"}
    main = by_id["main"]
    assert (main["main"], main["state"]) == (True, "not_connected")
    assert main["connect_hint"] == inbox_routes.MAIN_CONNECT_HINTS["smtp"]
    two = by_id[inboxes.two]
    assert (two["state"], two["paused_reason"], two["name"]) == (
        "paused",
        "bounces rising",
        "Side Desk",
    )
    three = by_id[inboxes.three]
    assert (three["state"], three["cold_cap"], three["cap_is_yours"]) == ("sending", 25, True)
    assert three["warmup_started_at"] == "2026-11-02"
    assert three["name"] == "Pat Example"  # no name of its own: the persona's
    desk = by_id["desk-smtp"]
    assert (desk["state"], desk["connection"], desk["cold_cap"], desk["cap_is_yours"]) == (
        "sending",
        "smtp",
        30,
        False,
    )
    assert data["pools"] == {inboxes.campaign: sorted(["main", inboxes.two, inboxes.three])}
    assert [c["id"] for c in data["campaigns"]] == [inboxes.campaign]
    assert data["connecting"] == IDLE
    assert data["can_connect"] == {"gmail": False, "microsoft": False}
    for secret in (PASSWORD, smtp_ref("desk-smtp"), "smtp.roofing.example"):
        assert secret not in r.text
    assert snapshot(db) == before
    assert agent_calls(db) == [("GET", "/api/inboxes", 200)]


# ── POST /api/inboxes/{id}/pause ──


def test_you_pause_an_inbox_with_your_reason(inboxes, client):
    r = client.post(f"/api/inboxes/{inboxes.two}/pause", json={"reason": "  bounces rising  "})

    assert r.status_code == 200
    assert r.json() == {"success": True, "paused": True, "address": TWO}
    assert mailbox(inboxes.db, inboxes.two)["paused_reason"] == "bounces rising"
    assert mailbox(inboxes.db, inboxes.three)["paused_reason"] == ""
    assert actions(inboxes.db, "inbox_paused") == [
        ("inbox_paused", "you", {"inbox": TWO, "reason": "bounces rising"})
    ]
    assert listed(client)[inboxes.two]["state"] == "paused"


def test_a_pause_without_a_reason_says_who_paused(inboxes, client, agent):
    by_agent = agent.post(f"/api/inboxes/{inboxes.two}/pause")
    by_you = client.post(f"/api/inboxes/{inboxes.three}/pause", json={"reason": "   "})

    assert by_agent.status_code == by_you.status_code == 200
    assert mailbox(inboxes.db, inboxes.two)["paused_reason"] == "paused by your coding agent"
    assert mailbox(inboxes.db, inboxes.three)["paused_reason"] == "paused by you"
    assert actions(inboxes.db, "inbox_paused") == [
        ("inbox_paused", "agent", {"inbox": TWO, "reason": "paused by your coding agent"}),
        ("inbox_paused", "you", {"inbox": THREE, "reason": "paused by you"}),
    ]
    assert agent_calls(inboxes.db) == [("POST", f"/api/inboxes/{inboxes.two}/pause", 200)]


def test_a_pause_reason_is_kept_to_200_characters(inboxes, client):
    r = client.post(f"/api/inboxes/{inboxes.two}/pause", json={"reason": "b" * 250})

    assert r.status_code == 200
    assert mailbox(inboxes.db, inboxes.two)["paused_reason"] == "b" * 200
    assert actions(inboxes.db, "inbox_paused")[0][2]["reason"] == "b" * 200


def test_a_pause_reason_that_isnt_text_is_refused_not_a_crash(inboxes, client):
    """Every other inbox route answers bad input with a 400; this one raises
    AttributeError (.strip() on a number or list) and answers 500."""
    before = snapshot(inboxes.db)
    with TestClient(
        dash.app,
        base_url=ORIGIN,
        headers={"Authorization": client.headers["Authorization"]},
        raise_server_exceptions=False,
    ) as http:
        answers = {
            repr(reason): http.post(
                f"/api/inboxes/{inboxes.two}/pause", json={"reason": reason}
            ).status_code
            for reason in (5, True, ["bounces"])
        }

    assert snapshot(inboxes.db) == before
    assert answers == {"5": 400, "True": 400, "['bounces']": 400}


def test_with_agent_access_off_the_agent_cannot_pause_or_read(inboxes, client, agent):
    assert client.post("/api/agent/access", json={"access": "off"}).json()["success"]
    before = snapshot(inboxes.db)
    path = f"/api/inboxes/{inboxes.two}/pause"

    paused = agent.post(path, json={"reason": "bounces rising"})
    read = agent.get("/api/inboxes")

    assert paused.status_code == read.status_code == 403
    assert paused.json()["error"] == "agent_off"
    assert snapshot(inboxes.db) == before
    assert mailbox(inboxes.db, inboxes.two)["paused_reason"] == ""
    assert agent_calls(inboxes.db) == [("POST", path, 403), ("GET", "/api/inboxes", 403)]


# ── Any route on an inbox that isn't connected ──

REFUSED_404 = {
    "pause": (
        NOT_CONNECTED + " The main mailbox pauses with all sending, on the Outbox tab.",
        {"reason": "bounces rising"},
    ),
    "resume": (NOT_CONNECTED, None),
    "cap": (
        NOT_CONNECTED
        + " The main mailbox's cap is channels.email.per_inbox_daily_cap in sellbird.yaml.",
        {"cap": 12},
    ),
    "name": (NOT_CONNECTED, {"name": "Front Desk"}),
    "remove": (NOT_CONNECTED, {"confirm": TWO}),
    "test": (NOT_CONNECTED, None),
}


@pytest.mark.parametrize("action", list(REFUSED_404))
def test_an_inbox_that_isnt_connected_is_404_and_nothing_changes(inboxes, client, check, action):
    message, body = REFUSED_404[action]
    execute(inboxes.db, "UPDATE mailboxes SET state = 'retired' WHERE id = ?", (inboxes.two,))
    before = snapshot(inboxes.db)

    answers = {
        target: client.post(f"/api/inboxes/{target}/{action}", json=body)
        for target in ("no-such-inbox", "main", inboxes.two)
    }

    assert {t: (r.status_code, r.json()) for t, r in answers.items()} == {
        t: (404, {"success": False, "message": message}) for t in answers
    }
    assert snapshot(inboxes.db) == before
    assert check.rows == []


# ── POST /api/inboxes/{id}/resume ──


def test_you_resume_an_inbox_and_the_agent_cannot(inboxes, client, agent):
    db, two = inboxes.db, inboxes.two
    execute(db, "UPDATE mailboxes SET paused_reason = 'bounces rising' WHERE id = ?", (two,))

    refused = agent.post(f"/api/inboxes/{two}/resume")

    assert refused.status_code == 403 and refused.json()["error"] == "user_only"
    assert mailbox(db, two)["paused_reason"] == "bounces rising"
    assert actions(db, "inbox_resumed") == []

    resumed = client.post(f"/api/inboxes/{two}/resume")

    assert resumed.json() == {"success": True}
    assert mailbox(db, two)["paused_reason"] == ""
    assert actions(db, "inbox_resumed") == [("inbox_resumed", "you", {"inbox": TWO})]
    assert listed(client)[two]["state"] == "sending"
    assert agent_calls(db) == [("POST", f"/api/inboxes/{two}/resume", 403)]


# ── POST /api/inboxes/{id}/cap ──


def test_your_cap_is_stored_and_null_gives_the_default_back(inboxes, client):
    db, two = inboxes.db, inboxes.two
    path = f"/api/inboxes/{two}/cap"

    assert client.post(path, json={"cap": 12}).json() == {"success": True}
    assert mailbox(db, two)["cap_override"] == 12
    assert (listed(client)[two]["cold_cap"], listed(client)[two]["cap_is_yours"]) == (12, True)

    for cap in (1, 500):  # both ends of the range
        assert client.post(path, json={"cap": cap}).status_code == 200
        assert mailbox(db, two)["cap_override"] == cap

    assert client.post(path, json={"cap": None}).json() == {"success": True}
    assert mailbox(db, two)["cap_override"] is None
    assert (listed(client)[two]["cold_cap"], listed(client)[two]["cap_is_yours"]) == (30, False)
    assert mailbox(db, inboxes.three)["cap_override"] is None
    assert [details["cap"] for _, _, details in actions(db, "inbox_cap")] == [12, 1, 500, None]
    assert {(who, details["inbox"]) for _, who, details in actions(db, "inbox_cap")} == {
        ("you", TWO)
    }


def test_a_cap_that_isnt_a_whole_number_from_1_to_500_changes_nothing(inboxes, client, agent):
    db, two = inboxes.db, inboxes.two
    execute(db, "UPDATE mailboxes SET cap_override = 20 WHERE id = ?", (two,))
    before = snapshot(db)
    path = f"/api/inboxes/{two}/cap"

    answers = [
        (cap, (r := client.post(path, json={"cap": cap})).status_code, r.json()["message"])
        for cap in (0, -3, 501, 12.5, "12", True, [12])
    ]
    by_agent = agent.post(path, json={"cap": 40})

    assert answers == [(cap, 400, CAP_RULE) for cap in (0, -3, 501, 12.5, "12", True, [12])]
    assert by_agent.status_code == 403
    assert snapshot(db) == before
    assert mailbox(db, two)["cap_override"] == 20


# ── POST /api/inboxes/{id}/name ──


def test_your_name_for_an_inbox_is_stored_trimmed(inboxes, client):
    db, two = inboxes.db, inboxes.two
    path = f"/api/inboxes/{two}/name"

    for sent, stored, shown in (
        ("  Front Desk  ", "Front Desk", "Front Desk"),
        ("x" * 100, "x" * 100, "x" * 100),
        ("", "", "Pat Example"),  # no name of its own: the persona's
    ):
        assert client.post(path, json={"name": sent}).json() == {"success": True}
        assert mailbox(db, two)["display_name"] == stored
        assert listed(client)[two]["name"] == shown

    assert mailbox(db, inboxes.three)["display_name"] == ""


def test_a_name_that_could_break_the_from_line_changes_nothing(inboxes, client, agent):
    before = snapshot(inboxes.db)
    path = f"/api/inboxes/{inboxes.two}/name"
    names = ("Front\nDesk", "Front\rDesk", "<Front Desk>", 'Front "Desk"', "x" * 101, 42, None)

    answers = [
        (name, (r := client.post(path, json={"name": name})).status_code, r.json()["message"])
        for name in names
    ]
    by_agent = agent.post(path, json={"name": "Agent Desk"})

    assert answers == [(name, 400, NAME_RULE) for name in names]
    assert by_agent.status_code == 403
    assert snapshot(inboxes.db) == before
    assert mailbox(inboxes.db, inboxes.two)["display_name"] == "Side Desk"


# ── POST /api/inboxes/{id}/remove ──


def test_removing_retires_the_inbox_and_takes_it_out_of_every_campaign(inboxes, client):
    db, two, three = inboxes.db, inboxes.two, inboxes.three

    r = client.post(f"/api/inboxes/{two}/remove", json={"confirm": TWO})

    assert r.json() == {"success": True}
    assert mailbox(db, two)["state"] == "retired"
    assert mailbox(db, three)["state"] == "active"
    assert pool(db, inboxes.campaign) == {MAIN, three}
    assert actions(db, "inbox_removed") == [("inbox_removed", "you", {"inbox": TWO})]
    data = client.get("/api/inboxes").json()
    assert two not in {i["id"] for i in data["inboxes"]}
    assert data["pools"] == {inboxes.campaign: sorted(["main", three])}


def test_removing_needs_that_inboxs_own_address_typed(inboxes, client):
    before = snapshot(inboxes.db)
    path = f"/api/inboxes/{inboxes.two}/remove"

    answers = [
        client.post(path, json=body)
        for body in ({}, {"confirm": None}, {"confirm": "yes"}, {"confirm": THREE})
    ]

    assert {(r.status_code, r.json()["message"]) for r in answers} == {
        (400, "Type the inbox's address to confirm: threads it started end.")
    }
    assert snapshot(inboxes.db) == before


def test_an_inbox_removed_and_connected_again_is_the_same_row_unpaused(inboxes, client, check):
    db, two = inboxes.db, inboxes.two
    execute(
        db,
        "UPDATE mailboxes SET paused_reason = 'bounces rising', cap_override = 12 WHERE id = ?",
        (two,),
    )

    removed = client.post(f"/api/inboxes/{two}/remove", json={"confirm": TWO})
    again = client.post("/api/inboxes/connect/smtp", json={**SMTP, "address": TWO})

    assert removed.status_code == again.status_code == 200
    row = mailbox(db, two)
    assert (row["state"], row["connection"], row["paused_reason"], row["cap_override"]) == (
        "active",
        "smtp",
        "",
        None,
    )
    assert row["credential_ref"] == smtp_ref(two)
    assert count(db, "mailboxes", "address = ?", (TWO,)) == 1
    assert inboxes.keychain.written == {smtp_ref(two): PASSWORD}


# ── POST /api/inboxes/connect/smtp ──


def test_an_smtp_inbox_is_stored_with_its_password_only_in_the_keychain(
    inboxes, client, check, held_day
):
    db = inboxes.db
    warmup = (held_day - timedelta(days=10)).isoformat()

    r = client.post("/api/inboxes/connect/smtp", json={**SMTP, "warmup_started": warmup})

    assert r.status_code == 200, r.text
    assert r.json() == {
        "success": True,
        "address": NEW,
        "test_ok": True,
        "test_detail": "Signed in.",
    }
    row = one(db, "SELECT * FROM mailboxes WHERE address = ?", (NEW,))
    assert row is not None
    ref = smtp_ref(row["id"])
    assert {k: row[k] for k in ("display_name", "provider", "connection", "state")} == {
        "display_name": "Front Desk",
        "provider": "smtp",
        "connection": "smtp",
        "state": "active",
    }
    assert (row["paused_reason"], row["cap_override"], row["credential_ref"]) == ("", None, ref)
    assert row["warmup_started_at"] == warmup
    assert json.loads(row["settings_json"]) == {
        "host": "smtp.roofing.example",
        "username": NEW,
        "port": 465,
        "imap_host": "imap.roofing.example",
        "imap_port": 993,
    }
    assert inboxes.keychain.written == {ref: PASSWORD}
    assert PASSWORD not in everything_in(db) and PASSWORD not in r.text
    assert actions(db, "inbox_connected") == [
        ("inbox_connected", "you", {"inbox": NEW, "provider": "smtp"})
    ]
    assert [seen["id"] for seen in check.rows if seen] == [row["id"]]
    page = client.get("/api/inboxes")
    assert {i["id"]: i["state"] for i in page.json()["inboxes"]}[row["id"]] == "sending"
    for secret in (PASSWORD, ref, "smtp.roofing.example"):
        assert secret not in page.text


SMTP_REFUSED = [
    pytest.param({"password": ""}, PASSWORD_PLEASE, id="no password"),
    pytest.param({"password": None}, PASSWORD_PLEASE, id="null password"),
    pytest.param({"password": "p" * 1025}, PASSWORD_PLEASE, id="password too long"),
    pytest.param({"smtp_host": "   "}, HOST_PLEASE, id="blank host"),
    pytest.param({"imap_host": 993}, HOST_PLEASE, id="imap host not text"),
    pytest.param({"username": ["desk"]}, HOST_PLEASE, id="username not text"),
    pytest.param({"smtp_port": 0}, PORT_RULE, id="port 0"),
    pytest.param({"imap_port": 65536}, PORT_RULE, id="port too high"),
    pytest.param({"smtp_port": True}, PORT_RULE, id="port true"),
    pytest.param({"smtp_port": "587"}, PORT_RULE, id="port as text"),
    pytest.param({"address": "front desk"}, ADDRESS_PLEASE, id="address without @"),
    pytest.param({"address": "d" * 250 + "@roofing.example"}, ADDRESS_PLEASE, id="long address"),
    pytest.param({"address": None}, ADDRESS_PLEASE, id="no address"),
    pytest.param({"name": "Front\nDesk"}, NAME_RULE, id="name on two lines"),
    pytest.param({"name": "<Front Desk>"}, NAME_RULE, id="name with brackets"),
    pytest.param(
        {"warmup_started": 20261101}, "Give the warmup start as YYYY-MM-DD.", id="warmup not text"
    ),
    pytest.param(
        {"warmup_started": "last spring"},
        "Give the day this inbox started warming up as YYYY-MM-DD, "
        "or leave it out for an established inbox.",
        id="warmup not a date",
    ),
    pytest.param(
        {"warmup_started": FUTURE}, "The warmup start can't be in the future.", id="future warmup"
    ),
    pytest.param({"address": YOURS}, "That's already your main mailbox.", id="the main mailbox"),
    pytest.param({"address": TWO.upper()}, "That inbox is already connected.", id="duplicate"),
]


@pytest.mark.parametrize("change,message", SMTP_REFUSED)
def test_a_refused_smtp_connect_stores_nothing(inboxes, client, check, held_day, change, message):
    before = snapshot(inboxes.db)

    r = client.post("/api/inboxes/connect/smtp", json={**SMTP, **change})

    assert (r.status_code, r.json()) == (400, {"success": False, "message": message})
    assert snapshot(inboxes.db) == before
    assert inboxes.keychain.written == {}
    assert check.rows == []


@pytest.mark.parametrize("kind", ["smtp", "gmail", "microsoft"])
def test_while_instantly_sends_no_inbox_can_be_connected(inboxes, client, monkeypatch, check, kind):
    use(monkeypatch, "instantly", BothEnv)
    before = snapshot(inboxes.db)

    r = client.post(f"/api/inboxes/connect/{kind}", json=SMTP)

    assert r.status_code == 400
    assert r.json()["message"].startswith("Your sending provider is Instantly.")
    assert snapshot(inboxes.db) == before
    assert inboxes.keychain.written == {}
    assert (inboxes.sign_in.calls, check.rows) == ([], [])
    assert client.get(STATUS).json() == IDLE


def test_only_gmail_microsoft_and_smtp_inboxes_can_be_connected(inboxes, client, check):
    before = snapshot(inboxes.db)

    r = client.post("/api/inboxes/connect/fax", json=SMTP)

    assert (r.status_code, r.json()) == (
        404,
        {"success": False, "message": "Connect gmail, microsoft or smtp."},
    )
    assert snapshot(inboxes.db) == before
    assert (inboxes.keychain.written, check.rows) == ({}, [])


# ── POST /api/inboxes/connect/gmail|microsoft, and the job's status ──


@pytest.mark.parametrize(
    "kind,env,provider",
    [
        pytest.param("gmail", GoogleEnv, "google", id="gmail"),
        pytest.param("microsoft", MicrosoftEnv, "microsoft", id="microsoft"),
    ],
)
def test_a_sign_in_runs_in_the_background_and_keeps_only_the_refresh_token(
    inboxes, client, monkeypatch, check, kind, env, provider
):
    use(monkeypatch, "smtp", env)
    inboxes.sign_in.result = TOKEN
    inboxes.sign_in.hold()
    db = inboxes.db

    async def connect():
        async with as_you(client) as http:
            try:
                started = await http.post(
                    f"/api/inboxes/connect/{kind}",
                    json={"address": " Desk@Roofing.example ", "name": "Front Desk"},
                )
                waiting = (await http.get(STATUS)).json()
                second = await http.post(
                    f"/api/inboxes/connect/{kind}", json={"address": "office@roofing.example"}
                )
                still = (await http.get(STATUS)).json()
                stored_while_open = count(db, "mailboxes", "address = ?", (NEW,))
            finally:
                inboxes.sign_in.finish.set()
            await inbox_routes._connect_task
            done = (await http.get(STATUS)).json()
        return started, waiting, second, still, stored_while_open, done

    started, waiting, second, still, stored_while_open, done = run(connect())

    assert started.json() == {"success": True, "started": True}
    assert waiting == {"state": "waiting", "kind": kind, "address": NEW, "message": ""}
    assert second.status_code == 409 and still == waiting  # the open sign-in is untouched
    assert stored_while_open == 0
    assert done == {"state": "connected", "kind": kind, "address": NEW, "message": ""}
    assert inboxes.sign_in.calls == [(kind, NEW, False)]
    row = one(db, "SELECT * FROM mailboxes WHERE address = ?", (NEW,))
    assert row is not None
    ref = oauth_ref(row["id"])
    assert (row["provider"], row["connection"], row["display_name"], row["state"]) == (
        provider,
        "oauth",
        "Front Desk",
        "active",
    )
    assert row["credential_ref"] == ref
    assert {k: json.loads(v) for k, v in inboxes.keychain.written.items()} == {
        ref: {"refresh_token": "rt-example-refresh"}
    }
    stored = everything_in(db)
    assert "rt-example-refresh" not in stored and "at-example-access" not in stored
    assert actions(db, "inbox_connected") == [
        ("inbox_connected", "you", {"inbox": NEW, "provider": kind})
    ]
    assert [seen["id"] for seen in check.rows if seen] == [row["id"]]


def test_a_sign_in_that_doesnt_finish_connects_nothing(inboxes, client, monkeypatch, check):
    use(monkeypatch, "smtp", GoogleEnv)
    before = snapshot(inboxes.db)

    started, status = run(start_and_finish(client, "/api/inboxes/connect/gmail", {"address": NEW}))

    assert started.json() == {"success": True, "started": True}
    assert status == {
        "state": "failed",
        "kind": "gmail",
        "address": NEW,
        "message": NOT_FINISHED + " Nothing was connected.",
    }
    assert snapshot(inboxes.db) == before
    assert (inboxes.keychain.written, check.rows) == ({}, [])


@pytest.mark.parametrize(
    "body,message",
    [
        pytest.param({"address": TWO}, "That inbox is already connected.", id="duplicate"),
        pytest.param({"address": YOURS}, "That's already your main mailbox.", id="main mailbox"),
        pytest.param(
            {"address": NEW, "warmup_started": FUTURE},
            "The warmup start can't be in the future.",
            id="future warmup",
        ),
    ],
)
def test_a_signed_in_inbox_that_cant_be_added_stores_nothing(
    inboxes, client, monkeypatch, check, held_day, body, message
):
    use(monkeypatch, "smtp", MicrosoftEnv)
    inboxes.sign_in.result = TOKEN
    before = snapshot(inboxes.db)

    _, status = run(start_and_finish(client, "/api/inboxes/connect/microsoft", body))

    assert (status["state"], status["message"]) == ("failed", message)
    assert snapshot(inboxes.db) == before
    assert (inboxes.keychain.written, check.rows) == ({}, [])


def test_with_the_keychain_locked_an_smtp_inbox_is_not_connected(
    inboxes, client, monkeypatch, check
):
    locked = SecretStore(backend=LockedKeychain())
    monkeypatch.setattr(inbox_routes, "_secrets", lambda: locked)
    before = snapshot(inboxes.db)

    r = client.post("/api/inboxes/connect/smtp", json=SMTP)

    assert (r.status_code, r.json()["message"]) == (400, LOCKED)
    assert snapshot(inboxes.db) == before
    assert check.rows == []


def test_with_the_keychain_locked_a_signed_in_inbox_is_not_connected(
    inboxes, client, monkeypatch, check
):
    use(monkeypatch, "smtp", GoogleEnv)
    locked = SecretStore(backend=LockedKeychain())
    monkeypatch.setattr(inbox_routes, "_secrets", lambda: locked)
    inboxes.sign_in.result = TOKEN
    before = snapshot(inboxes.db)

    _, status = run(start_and_finish(client, "/api/inboxes/connect/gmail", {"address": NEW}))

    assert (status["state"], status["message"]) == ("failed", LOCKED)
    assert snapshot(inboxes.db) == before
    assert check.rows == []


@pytest.mark.parametrize(
    "path,body",
    [
        pytest.param("/api/inboxes/connect/gmail", {"address": NEW}, id="an inbox"),
        pytest.param("/api/inboxes/main/connect", None, id="the main mailbox"),
    ],
)
def test_a_sign_in_that_breaks_says_so_and_changes_nothing(
    inboxes, client, monkeypatch, check, path, body
):
    use(monkeypatch, "gmail", GoogleEnv)
    inboxes.sign_in.error = OSError("port 8765 is already in use")
    before = snapshot(inboxes.db)

    started, status = run(start_and_finish(client, path, body))

    assert started.status_code == 200
    assert (status["state"], status["message"]) == (
        "failed",
        "Connecting failed. See the dashboard log.",
    )
    assert snapshot(inboxes.db) == before
    assert (inboxes.keychain.written, check.rows) == ({}, [])


@pytest.mark.parametrize(
    "kind,message",
    [
        pytest.param("gmail", "Google sign-in isn't set up yet.", id="gmail"),
        pytest.param("microsoft", "Microsoft sign-in isn't set up yet.", id="microsoft"),
    ],
)
def test_a_sign_in_without_its_client_never_opens(inboxes, client, check, kind, message):
    before = snapshot(inboxes.db)

    r = client.post(f"/api/inboxes/connect/{kind}", json={"address": NEW})

    assert r.status_code == 400 and r.json()["message"].startswith(message)
    assert inboxes.sign_in.calls == []
    assert client.get(STATUS).json() == IDLE
    assert snapshot(inboxes.db) == before


# ── POST /api/inboxes/main/connect ──


@pytest.mark.parametrize(
    "provider,env,message",
    [
        pytest.param("smtp", BothEnv, BROWSER_ONLY, id="smtp"),
        pytest.param("instantly", BothEnv, BROWSER_ONLY, id="instantly"),
        pytest.param("gmail", Env, "Google sign-in isn't set up yet.", id="gmail, no client"),
        pytest.param(
            "microsoft",
            NotAGuidEnv,
            "The Microsoft Application (client) ID in Settings isn't a real one.",
            id="microsoft, client id not a guid",
        ),
    ],
)
def test_the_main_mailbox_sign_in_is_refused_before_a_browser_opens(
    inboxes, client, monkeypatch, provider, env, message
):
    use(monkeypatch, provider, env)
    before = snapshot(inboxes.db)

    r = client.post("/api/inboxes/main/connect")

    assert r.status_code == 400 and r.json()["message"].startswith(message)
    assert inboxes.sign_in.calls == []
    assert client.get(STATUS).json() == IDLE
    assert snapshot(inboxes.db) == before


def test_the_main_mailbox_signs_in_in_the_background_and_it_is_logged(inboxes, client, monkeypatch):
    use(monkeypatch, "gmail", GoogleEnv)
    inboxes.sign_in.result = {"main": True}
    inboxes.sign_in.hold()

    async def connect():
        async with as_you(client) as http:
            try:
                started = await http.post("/api/inboxes/main/connect")
                waiting = (await http.get(STATUS)).json()
                again = await http.post("/api/inboxes/main/connect")
                an_inbox = await http.post("/api/inboxes/connect/gmail", json={"address": NEW})
            finally:
                inboxes.sign_in.finish.set()
            await inbox_routes._connect_task
            done = (await http.get(STATUS)).json()
        return started, waiting, again, an_inbox, done

    started, waiting, again, an_inbox, done = run(connect())

    assert started.json() == {"success": True, "started": True, "kind": "gmail"}
    assert waiting == {"state": "waiting", "kind": "gmail", "address": YOURS, "message": ""}
    assert again.status_code == an_inbox.status_code == 409  # one sign-in at a time
    assert done == {"state": "connected", "kind": "gmail", "address": YOURS, "message": ""}
    assert inboxes.sign_in.calls == [("gmail", YOURS, True)]
    assert actions(inboxes.db, "inbox_connected") == [
        ("inbox_connected", "you", {"inbox": YOURS, "provider": "gmail"})
    ]
    assert count(inboxes.db, "mailboxes") == 2  # the main mailbox has no row
    assert inboxes.keychain.written == {}  # its token goes to its own file


def test_a_main_mailbox_sign_in_that_doesnt_finish_changes_nothing(inboxes, client, monkeypatch):
    use(monkeypatch, "microsoft", MicrosoftEnv)
    before = snapshot(inboxes.db)

    started, status = run(start_and_finish(client, "/api/inboxes/main/connect"))

    assert started.json() == {"success": True, "started": True, "kind": "microsoft"}
    assert status == {
        "state": "failed",
        "kind": "microsoft",
        "address": YOURS,
        "message": NOT_FINISHED + " Nothing changed.",
    }
    assert snapshot(inboxes.db) == before


# ── POST /api/inboxes/{id}/test ──


def test_testing_an_inbox_answers_with_what_its_server_said_and_writes_nothing(inboxes, client):
    before = snapshot(inboxes.db)

    r = client.post(f"/api/inboxes/{inboxes.two}/test")

    assert r.json() == {"success": True, "ok": True, "detail": f"signed in as {TWO}"}
    assert snapshot(inboxes.db) == before


def test_a_failed_test_names_only_the_kind_of_failure(inboxes, client):
    extensions.registry().add_mailbox_connection("unreachable", lambda row, **_: Unreachable())
    store = MailboxStore(str(inboxes.db))
    run(
        store.add_mailbox(
            mailbox_id="desk-down", address=NEW, provider="fake", connection="unreachable"
        )
    )
    run(
        store.add_mailbox(
            mailbox_id="desk-unknown",
            address="office@roofing.example",
            provider="fake",
            connection="carrier-pigeon",
        )
    )
    before = snapshot(inboxes.db)

    down = client.post("/api/inboxes/desk-down/test")
    unknown = client.post("/api/inboxes/desk-unknown/test")

    assert down.json() == {
        "success": True,
        "ok": False,
        "detail": "Couldn't check the connection (RuntimeError).",
    }
    assert PASSWORD not in down.text and "535" not in down.text
    assert unknown.json() == {
        "success": True,
        "ok": False,
        "detail": "Couldn't build a connection to test.",
    }
    assert snapshot(inboxes.db) == before


# ── The agent's key, on every inbox route that is yours ──

YOURS_ALONE = [
    pytest.param("POST", "/api/inboxes/{two}/resume", None, id="resume"),
    pytest.param("POST", "/api/inboxes/{two}/cap", {"cap": 500}, id="cap"),
    pytest.param("POST", "/api/inboxes/{two}/name", {"name": "Agent Desk"}, id="name"),
    pytest.param("POST", "/api/inboxes/{two}/remove", {"confirm": TWO}, id="remove"),
    pytest.param("POST", "/api/inboxes/{two}/test", None, id="test"),
    pytest.param("POST", "/api/inboxes/connect/smtp", SMTP, id="connect smtp"),
    pytest.param("POST", "/api/inboxes/connect/gmail", {"address": NEW}, id="connect gmail"),
    pytest.param("POST", "/api/inboxes/main/connect", None, id="connect main"),
    pytest.param("GET", STATUS, None, id="sign-in status"),
]


@pytest.mark.parametrize("method,path,body", YOURS_ALONE)
def test_the_agent_cannot_use_an_inbox_route_that_is_yours(
    inboxes, client, agent, monkeypatch, check, method, path, body
):
    use(monkeypatch, "gmail", GoogleEnv)  # a sign-in could start, if the call got through
    execute(
        inboxes.db,
        "UPDATE mailboxes SET paused_reason = 'bounces rising' WHERE id = ?",
        (inboxes.two,),
    )
    before = snapshot(inboxes.db)
    path = path.format(two=inboxes.two)

    r = agent.request(method, path, json=body)

    assert r.status_code == 403 and r.json()["error"] == "user_only"
    assert snapshot(inboxes.db) == before
    assert inboxes.keychain.written == {}
    assert (inboxes.sign_in.calls, check.rows) == ([], [])
    assert client.get(STATUS).json() == IDLE
    assert agent_calls(inboxes.db) == [(method, path, 403)]


# ── Who did it, in GET /api/agent/report ──


def test_what_you_change_on_an_inbox_shows_as_yours_in_the_agent_report(inboxes, client, check):
    """The report's "who" comes from the actions log, where these routes
    write agent="you" for the user: every change you make reads as yours,
    never as your agent's."""
    db, two, three = inboxes.db, inboxes.two, inboxes.three
    done = [
        client.post(f"/api/inboxes/{two}/pause", json={"reason": "bounces rising"}),
        client.post(f"/api/inboxes/{two}/resume"),
        client.post(f"/api/inboxes/{three}/cap", json={"cap": 12}),
        client.post(f"/api/inboxes/{three}/remove", json={"confirm": THREE}),
        client.post("/api/inboxes/connect/smtp", json=SMTP),
    ]
    assert [r.status_code for r in done] == [200] * 5
    # Each of the five writes is in its row, not just in the report.
    assert (mailbox(db, two)["state"], mailbox(db, two)["paused_reason"]) == ("active", "")
    assert (mailbox(db, three)["state"], mailbox(db, three)["cap_override"]) == ("retired", 12)
    assert pool(db, inboxes.campaign) == {MAIN, two}
    connected = one(db, "SELECT * FROM mailboxes WHERE address = ?", (NEW,))
    assert (connected["state"], connected["provider"]) == ("active", "smtp")

    report = client.get("/api/agent/report", params={"limit": 50})

    assert report.status_code == 200
    who = {
        item["action_type"]: item["who"]
        for item in report.json()["log"]
        if item["action_type"].startswith("inbox_")
    }
    assert who == dict.fromkeys(
        ("inbox_paused", "inbox_resumed", "inbox_cap", "inbox_removed", "inbox_connected"), "you"
    )


def test_the_agents_pause_shows_once_as_the_agents_in_the_report(inboxes, client, agent):
    r = agent.post(f"/api/inboxes/{inboxes.two}/pause", json={"reason": "bounces rising"})
    assert r.status_code == 200
    assert mailbox(inboxes.db, inboxes.two)["paused_reason"] == "bounces rising"
    assert mailbox(inboxes.db, inboxes.three)["paused_reason"] == ""

    log = client.get("/api/agent/report", params={"limit": 50}).json()["log"]

    assert [
        (item["action_type"], item["who"], item["via"], item["details"])
        for item in log
        if item["action_type"] in ("inbox_paused", "agent_call")
    ] == [("inbox_paused", "agent", "key", {"inbox": TWO, "reason": "bounces rising"})]
