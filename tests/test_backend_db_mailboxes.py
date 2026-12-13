"""Database layer: extra sending inboxes (sellbird/mailboxes.py).

Rows are read back with plain sqlite3; sign-ins go to an in-memory keychain
(MemorySecretBackend), never the real one. No network: no provider built
here ever connects. Addresses are invented (example.com, .example).
"""

import json
import logging
import sqlite3

import keyring.errors
import pytest

from sellbird import extensions, mailboxes
from sellbird.integrations.gmail import GmailProvider
from sellbird.integrations.microsoft import MicrosoftProvider
from sellbird.integrations.smtp_mail import SmtpImapProvider, SmtpSettings
from sellbird.mailboxes import (
    MAIN,
    ConnectRefused,
    Inbox,
    Inboxes,
    KeychainTokenSource,
    MailboxExists,
    MailboxStore,
    Route,
    TokenTooLarge,
)
from sellbird.secrets import SERVICE, MemorySecretBackend, SecretStore
from tests.helpers.backend_db import add_outbox_row
from tests.helpers.db import count, insert, one, rows, snapshot, table
from tests.helpers.mailboxes import Box


class _Config:
    """Just what connecting and routing read from a config."""

    class persona:
        name = "Pat Example"
        email = "owner@example.com"

    class channels:
        class email:
            provider = "smtp"


class _LockedBackend:
    """A keychain that exists but refuses every request."""

    def get_password(self, service, ref):
        raise keyring.errors.KeyringError("locked")

    def set_password(self, service, ref, value):
        raise keyring.errors.KeyringError("locked")


def _secrets(backend=None) -> SecretStore:
    return SecretStore(backend=backend or MemorySecretBackend(), env={})


def _mailbox(store: MailboxStore, mid: str) -> dict:
    return one(store.db_path, "SELECT * FROM mailboxes WHERE id = ?", (mid,))


@pytest.fixture
def store(state) -> MailboxStore:
    return MailboxStore(state.db_path)


# ── add_mailbox and the per-inbox settings ──


@pytest.mark.asyncio
async def test_add_mailbox_writes_every_column(store):
    mid = await store.add_mailbox(
        mailbox_id="mb1",
        address="  Sales@Example.COM ",
        provider="smtp",
        connection="smtp",
        display_name="  Pat at Example ",
        credential_ref="mailbox:mb1:smtp",
        settings={"host": "smtp.example", "port": 587},
        warmup_started_at="2026-12-01",
    )

    row = _mailbox(store, mid)
    assert row.pop("created_at")
    assert row == {
        "id": "mb1",
        "address": "sales@example.com",
        "display_name": "Pat at Example",
        "provider": "smtp",
        "connection": "smtp",
        "state": "active",
        "paused_reason": "",
        "cap_override": None,
        "credential_ref": "mailbox:mb1:smtp",
        "settings_json": '{"host": "smtp.example", "port": 587}',
        "warmup_started_at": "2026-12-01",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("address", "provider", "connection"),
    [
        ("no-at-sign.example", "smtp", "smtp"),
        ("pat@example.com", "carrier-pigeon", "smtp"),
        ("pat@example.com", "yahoo", "oauth"),
    ],
)
async def test_add_mailbox_refuses_bad_input_and_writes_nothing(
    store, address, provider, connection
):
    with pytest.raises(ValueError):
        await store.add_mailbox(
            mailbox_id="mb1", address=address, provider=provider, connection=connection
        )

    assert count(store.db_path, "mailboxes") == 0


@pytest.mark.asyncio
async def test_add_mailbox_same_address_raises_mailbox_exists(store):
    await store.add_mailbox(
        mailbox_id="mb1", address="a@example.com", provider="smtp", connection="smtp"
    )
    before = table(store.db_path, "mailboxes")

    with pytest.raises(MailboxExists):
        await store.add_mailbox(
            mailbox_id="mb2", address="A@example.com", provider="google", connection="oauth"
        )

    assert table(store.db_path, "mailboxes") == before


@pytest.mark.asyncio
async def test_add_mailbox_reusing_an_id_for_another_address_is_not_mailbox_exists(store):
    await store.add_mailbox(
        mailbox_id="mb1", address="a@example.com", provider="smtp", connection="smtp"
    )
    before = table(store.db_path, "mailboxes")

    with pytest.raises(sqlite3.IntegrityError, match="mailboxes.id"):
        await store.add_mailbox(
            mailbox_id="mb1", address="b@example.com", provider="smtp", connection="smtp"
        )

    assert table(store.db_path, "mailboxes") == before


@pytest.mark.asyncio
async def test_add_mailbox_brings_a_retired_inbox_back_with_its_new_connection(store):
    insert(
        store.db_path,
        "mailboxes",
        id="mb1",
        address="a@example.com",
        provider="smtp",
        connection="smtp",
        state="retired",
        paused_reason="bounces",
        cap_override=7,
        display_name="Old",
        credential_ref="mailbox:mb1:smtp",
        settings_json='{"x": 1}',
        warmup_started_at="2026-01-01",
        created_at="2026-01-01 00:00:00",
    )

    assert (
        await store.add_mailbox(
            mailbox_id="mb1",
            address="A@example.com",
            provider="google",
            connection="oauth",
            display_name="New",
            credential_ref="mailbox:mb1:oauth",
        )
        == "mb1"
    )

    assert table(store.db_path, "mailboxes") == [
        {
            "id": "mb1",
            "address": "a@example.com",
            "display_name": "New",
            "provider": "google",
            "connection": "oauth",
            "state": "active",
            "paused_reason": "",
            "cap_override": None,
            "credential_ref": "mailbox:mb1:oauth",
            "settings_json": "{}",
            "warmup_started_at": None,
            "created_at": "2026-01-01 00:00:00",
        }
    ]


@pytest.mark.asyncio
async def test_pause_cap_and_name_write_only_that_inbox(store):
    for mid, addr in (("mb1", "a@example.com"), ("mb2", "b@example.com")):
        insert(store.db_path, "mailboxes", id=mid, address=addr, provider="smtp", connection="smtp")
    other = _mailbox(store, "mb2")

    assert await store.set_pause("mb1", "  too many bounces ")
    assert await store.set_cap("mb1", 40)
    assert await store.set_display_name("mb1", "  Pat ")
    row = _mailbox(store, "mb1")
    assert (row["paused_reason"], row["cap_override"], row["display_name"]) == (
        "too many bounces",
        40,
        "Pat",
    )

    assert await store.set_pause("mb1", "")
    assert await store.set_cap("mb1", None)
    row = _mailbox(store, "mb1")
    assert (row["paused_reason"], row["cap_override"]) == ("", None)

    for call in (
        store.set_pause("missing", "x"),
        store.set_cap("missing", 10),
        store.set_display_name("missing", "x"),
    ):
        assert await call is False
    assert _mailbox(store, "mb2") == other


@pytest.mark.asyncio
async def test_retire_marks_it_and_drops_it_from_every_campaign_pool(store):
    for mid, addr in (("mb1", "a@example.com"), ("mb2", "b@example.com")):
        insert(store.db_path, "mailboxes", id=mid, address=addr, provider="smtp", connection="smtp")
    for campaign, mid in (("c1", "mb1"), ("c1", "mb2"), ("c2", "mb1")):
        insert(store.db_path, "campaign_mailboxes", campaign_id=campaign, mailbox_id=mid)

    assert await store.retire("mb1") is True
    assert await store.retire("mb1") is False

    assert rows(store.db_path, "SELECT id, state FROM mailboxes ORDER BY id") == [
        {"id": "mb1", "state": "retired"},
        {"id": "mb2", "state": "active"},
    ]
    assert table(store.db_path, "campaign_mailboxes") == [
        {"campaign_id": "c1", "mailbox_id": "mb2"}
    ]


@pytest.mark.asyncio
async def test_set_campaign_pool_replaces_that_campaigns_pool_only(store):
    insert(store.db_path, "campaign_mailboxes", campaign_id="c1", mailbox_id="old")
    insert(store.db_path, "campaign_mailboxes", campaign_id="c2", mailbox_id="mb1")

    await store.set_campaign_pool("c1", ["mb1", "mb2", "mb1"])

    assert rows(
        store.db_path, "SELECT campaign_id, mailbox_id FROM campaign_mailboxes ORDER BY 1, 2"
    ) == [
        {"campaign_id": "c1", "mailbox_id": "mb1"},
        {"campaign_id": "c1", "mailbox_id": "mb2"},
        {"campaign_id": "c2", "mailbox_id": "mb1"},
    ]

    await store.set_campaign_pool("c1", [])
    assert table(store.db_path, "campaign_mailboxes") == [
        {"campaign_id": "c2", "mailbox_id": "mb1"}
    ]


@pytest.mark.asyncio
async def test_set_thread_mailbox_moves_only_that_threads_unsent_sequence_mail(store):
    add_outbox_row(store.db_path, "s1", "p1", step=1, status="pending_review")
    add_outbox_row(store.db_path, "s2", "p1", step=2, status="approved")
    add_outbox_row(store.db_path, "s3", "p1", step=3, status="sent", campaign_id="camp1")
    add_outbox_row(store.db_path, "r1", "p1", kind="reply", campaign_id="camp1", step=9)
    add_outbox_row(store.db_path, "o1", "p2", step=1)
    add_outbox_row(store.db_path, "x1", "p1", step=1, campaign_id="camp2")
    untouched = table(store.db_path, "outbox")[2:]

    await store.set_thread_mailbox("camp1", "p1", "mb1")

    assert rows(store.db_path, "SELECT id, mailbox_id FROM outbox WHERE mailbox_id != ''") == [
        {"id": "s1", "mailbox_id": "mb1"},
        {"id": "s2", "mailbox_id": "mb1"},
    ]
    assert table(store.db_path, "outbox")[2:] == untouched


# ── Keychain tokens ──


def test_keychain_token_keeps_only_what_a_refresh_needs():
    token = {"refresh_token": "r-1", "tenant": "t-1", "access_token": "a-1", "expires_in": 3600}

    assert json.loads(mailboxes.keychain_token(token)) == {"refresh_token": "r-1", "tenant": "t-1"}
    with pytest.raises(TokenTooLarge, match="Google"):
        mailboxes.keychain_token({"refresh_token": "r" * 1300}, "Google")


def test_keychain_token_source_reads_only_a_usable_sign_in(caplog):
    backend = MemorySecretBackend()
    source = KeychainTokenSource(_secrets(backend), "mailbox:mb1:oauth")

    assert source.load() is None  # nothing stored
    for stored in ('{"tenant": "t-1"}', '["refresh_token"]'):
        backend.set_password(SERVICE, "mailbox:mb1:oauth", stored)
        assert source.load() is None
    backend.set_password(SERVICE, "mailbox:mb1:oauth", "{not json")
    with caplog.at_level(logging.WARNING, logger="sellbird.mailboxes"):
        assert source.load() is None
    assert "Unreadable sign-in" in caplog.text

    backend.set_password(SERVICE, "mailbox:mb1:oauth", '{"refresh_token": "r-1"}')
    assert source.load() == {"refresh_token": "r-1"}
    assert repr(source) == "KeychainTokenSource('mailbox:mb1:oauth')"


def test_keychain_token_source_save_stores_the_trimmed_token():
    backend = MemorySecretBackend()
    source = KeychainTokenSource(_secrets(backend), "mailbox:mb1:oauth")

    source.save({"refresh_token": "r-2", "access_token": "a-2"})

    assert backend.get_password(SERVICE, "mailbox:mb1:oauth") == '{"refresh_token":"r-2"}'


def test_keychain_token_source_save_keeps_the_old_sign_in_when_it_cannot_store(caplog):
    backend = MemorySecretBackend()
    backend.set_password(SERVICE, "mailbox:mb1:oauth", '{"refresh_token":"old"}')
    source = KeychainTokenSource(_secrets(backend), "mailbox:mb1:oauth")

    with caplog.at_level(logging.WARNING, logger="sellbird.mailboxes"):
        source.save({"refresh_token": "r" * 1300})
        KeychainTokenSource(_secrets(_LockedBackend()), "mailbox:mb1:oauth").save(
            {"refresh_token": "new"}
        )

    assert backend.get_password(SERVICE, "mailbox:mb1:oauth") == '{"refresh_token":"old"}'
    assert "Kept the old sign-in" in caplog.text
    assert "keychain is unavailable" in caplog.text
    assert "r" * 50 not in caplog.text


def test_keychain_token_source_says_why_a_sign_in_is_missing():
    connected = KeychainTokenSource(_secrets(), "mailbox:mb1:oauth")
    locked = KeychainTokenSource(_secrets(_LockedBackend()), "mailbox:mb1:oauth")

    assert "isn't connected" in connected.missing_reason()
    assert "locked or unavailable" in locked.missing_reason()


# ── Building a provider from a row ──


def _row(**values) -> dict:
    row = {
        "id": "mb1",
        "address": "sales@example.com",
        "display_name": "",
        "provider": "smtp",
        "connection": "smtp",
        "state": "active",
        "settings_json": "{}",
    }
    row.update(values)
    return row


def test_build_provider_for_a_retired_inbox_is_none():
    assert (
        mailboxes.build_provider(
            _row(state="retired"), config=_Config, env=None, secrets=_secrets()
        )
        is None
    )


@pytest.mark.parametrize(
    ("provider", "cls"), [("google", GmailProvider), ("microsoft", MicrosoftProvider)]
)
def test_build_provider_oauth_reads_its_own_keychain_entry(provider, cls):
    backend = MemorySecretBackend()
    backend.set_password(SERVICE, "mailbox:mb1:oauth", '{"refresh_token": "r-1"}')

    built = mailboxes.build_provider(
        _row(provider=provider, connection="oauth", display_name=" Sales "),
        config=_Config,
        env=None,
        secrets=_secrets(backend),
    )

    assert isinstance(built, cls)
    assert (built.identity.address, built.identity.display_name) == ("sales@example.com", "Sales")
    assert built._tokens.load() == {"refresh_token": "r-1"}


def test_build_provider_oauth_with_an_unknown_provider_is_none():
    assert (
        mailboxes.build_provider(
            _row(provider="yahoo", connection="oauth"), config=_Config, env=None, secrets=_secrets()
        )
        is None
    )


def test_build_provider_unknown_connection_is_none(boxes):
    assert (
        mailboxes.build_provider(
            _row(connection="carrier-pigeon"), config=_Config, env=None, secrets=_secrets()
        )
        is None
    )


@pytest.mark.parametrize("stored", ["{bad json", '["host"]'])
def test_build_provider_smtp_survives_unreadable_settings(stored):
    backend = MemorySecretBackend()
    backend.set_password(SERVICE, "mailbox:mb1:smtp", "app-password")

    built = mailboxes.build_provider(
        _row(settings_json=stored), config=_Config, env=None, secrets=_secrets(backend)
    )

    assert isinstance(built, SmtpImapProvider)
    assert (built.smtp_host, built.smtp_user, built.smtp_pass) == (
        "",
        "sales@example.com",
        "app-password",
    )
    assert built.identity.display_name == "Pat Example"


def test_build_provider_smtp_drops_unknown_settings():
    built = mailboxes.build_provider(
        _row(settings_json='{"host": "smtp.example", "port": 2525, "password": "leak", "x": 1}'),
        config=_Config,
        env=None,
        secrets=_secrets(),
    )

    assert (built.smtp_host, built.smtp_port, built.smtp_pass) == ("smtp.example", 2525, "")


# ── Connecting ──


def test_check_warmup_start():
    assert mailboxes.check_warmup_start("  ") == ""
    assert mailboxes.check_warmup_start("2026-12-01T08:00:00") == "2026-12-01"
    for bad in ("2026-13-45", "yesterday", "2999-01-01"):
        with pytest.raises(ConnectRefused):
            mailboxes.check_warmup_start(bad)


@pytest.mark.asyncio
async def test_connect_smtp_mailbox_writes_the_row_and_the_password_apart(store):
    backend = MemorySecretBackend()
    settings = SmtpSettings(host="smtp.example", username="sales@example.com", password="pw-1")

    mid = await mailboxes.connect_smtp_mailbox(
        store,
        _secrets(backend),
        _Config,
        address="Sales@Example.com",
        display_name="Sales",
        warmup_started_at="",
        settings=settings,
    )

    row = _mailbox(store, mid)
    assert (row["address"], row["provider"], row["connection"], row["credential_ref"]) == (
        "sales@example.com",
        "smtp",
        "smtp",
        f"mailbox:{mid}:smtp",
    )
    assert "pw-1" not in json.dumps(row)
    assert json.loads(row["settings_json"])["host"] == "smtp.example"
    assert backend.get_password(SERVICE, f"mailbox:{mid}:smtp") == "pw-1"


@pytest.mark.asyncio
async def test_connect_smtp_mailbox_without_a_host_stores_nothing(store):
    backend = MemorySecretBackend()
    settings = SmtpSettings(host="", username="sales@example.com", password="pw-1")

    with pytest.raises(ConnectRefused, match="host"):
        await mailboxes.connect_smtp_mailbox(
            store,
            _secrets(backend),
            _Config,
            address="sales@example.com",
            display_name="",
            warmup_started_at="",
            settings=settings,
        )

    assert count(store.db_path, "mailboxes") == 0
    assert backend._data == {}


@pytest.mark.asyncio
async def test_insert_turns_a_duplicate_into_a_refusal(store):
    insert(
        store.db_path,
        "mailboxes",
        id="mb1",
        address="sales@example.com",
        provider="smtp",
        connection="smtp",
    )
    before = table(store.db_path, "mailboxes")

    with pytest.raises(ConnectRefused, match="already connected"):
        await mailboxes._insert(
            store, mailbox_id="mb2", address="sales@example.com", provider="smtp", connection="smtp"
        )

    assert table(store.db_path, "mailboxes") == before


# ── Routing reads and writes the outbox ──


def _inbox(mid: str, *, provider=None, paused: str = "") -> Inbox:
    return Inbox(
        id=mid,
        address=f"{mid}@example.com" if mid else "",
        name="",
        provider=provider,
        cap=30,
        sent_today=0,
        queued_first=0,
        paused_reason=paused,
    )


def _inboxes(store: MailboxStore, *boxes: Inbox) -> Inboxes:
    return Inboxes(store=store, inboxes={b.id: b for b in boxes})


@pytest.mark.asyncio
async def test_route_moves_an_unsent_first_email_off_an_inbox_that_is_gone(store):
    add_outbox_row(store.db_path, "s1", "p1", step=1, mailbox_id="gone")
    add_outbox_row(store.db_path, "s2", "p1", step=2, mailbox_id="gone", status="approved")
    add_outbox_row(store.db_path, "o1", "p2", step=1, mailbox_id="gone")
    untouched = table(store.db_path, "outbox")[2:]
    inboxes = _inboxes(store, _inbox("mb1", provider=Box("mb1@example.com")))
    item = {
        "kind": "sequence",
        "step": 1,
        "prospect_id": "p1",
        "campaign_id": "camp1",
        "mailbox_id": "gone",
    }

    assert await inboxes.route(item) == Route("send", "mb1")

    assert item["mailbox_id"] == "mb1"
    assert rows(store.db_path, "SELECT id, mailbox_id FROM outbox WHERE prospect_id = 'p1'") == [
        {"id": "s1", "mailbox_id": "mb1"},
        {"id": "s2", "mailbox_id": "mb1"},
    ]
    assert table(store.db_path, "outbox")[2:] == untouched
    assert inboxes.get("mb1").queued_first == 1


@pytest.mark.asyncio
async def test_route_holds_a_first_email_when_no_inbox_may_take_it(store):
    add_outbox_row(store.db_path, "s1", "p1", step=1, mailbox_id="gone")
    before = snapshot(store.db_path)
    inboxes = _inboxes(store, _inbox("mb1", provider=Box("mb1@example.com"), paused="bounces"))
    item = {
        "kind": "sequence",
        "step": 1,
        "prospect_id": "p1",
        "campaign_id": "camp1",
        "mailbox_id": "gone",
    }

    route = await inboxes.route(item)

    assert route == Route("hold", "gone", "no inbox is available for this campaign")
    assert snapshot(store.db_path) == before


@pytest.mark.asyncio
async def test_route_a_follow_up_staged_on_main_follows_its_first_email(store):
    add_outbox_row(store.db_path, "s1", "p1", step=1, status="sent", mailbox_id="mb1")
    inboxes = _inboxes(
        store,
        _inbox(MAIN, provider=Box("owner@example.com")),
        _inbox("mb1", provider=Box("mb1@example.com")),
    )
    item = {
        "kind": "sequence",
        "step": 2,
        "prospect_id": "p1",
        "campaign_id": "camp1",
        "mailbox_id": "",
    }

    assert await inboxes.route(item) == Route("send", "mb1")
    assert item["mailbox_id"] == "mb1"


@pytest.mark.asyncio
async def test_route_a_reply_leaves_from_its_conversations_inbox(store):
    insert(store.db_path, "conversations", id="conv1", prospect_id="p1", mailbox_id="mb1")
    inboxes = _inboxes(
        store,
        _inbox(MAIN, provider=Box("owner@example.com")),
        _inbox("mb1", provider=Box("mb1@example.com", configured=False)),
    )
    item = {"kind": "reply", "prospect_id": "p1", "conversation_id": "conv1", "mailbox_id": ""}

    route = await inboxes.route(item)

    assert route == Route("hold", "mb1", "mb1@example.com isn't connected")
    assert item["mailbox_id"] == "mb1"


@pytest.mark.asyncio
async def test_route_holds_mail_on_a_paused_inbox(store):
    inboxes = _inboxes(store, _inbox("mb1", provider=Box("mb1@example.com"), paused="bounces"))
    item = {"kind": "reply", "prospect_id": "p1", "mailbox_id": "mb1"}

    assert await inboxes.route(item) == Route("hold", "mb1", "its inbox is paused: bounces")


@pytest.mark.asyncio
async def test_load_inboxes_survives_an_inbox_that_cannot_be_built(store, boxes, caplog):
    def broken(row, *, config, env, secrets):
        raise ValueError("host=smtp.secret.example password=hunter2")

    extensions._REGISTRY.add_mailbox_connection("broken", broken)
    insert(
        store.db_path,
        "mailboxes",
        id="bad",
        address="bad@example.com",
        provider="x",
        connection="broken",
    )
    insert(
        store.db_path,
        "mailboxes",
        id="good",
        address="good@example.com",
        provider="x",
        connection="fake",
    )
    cache: dict = {}

    with caplog.at_level(logging.ERROR, logger="sellbird.mailboxes"):
        found = await mailboxes.load_inboxes(
            store, _Config, None, None, secrets=_secrets(), cache=cache
        )

    assert found.inboxes["bad"].provider is None
    assert found.inboxes["good"].provider is boxes["good@example.com"]
    assert set(cache) == {"good"}
    assert "bad@example.com: can't be used (ValueError)" in caplog.text
    assert "hunter2" not in caplog.text and "secret.example" not in caplog.text
