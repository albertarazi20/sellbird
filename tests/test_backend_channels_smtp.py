"""SMTP + IMAP: the message and connection Sellbird hands the server, how each
failure reaches the outbox row, and how the inbox is read.

aiosmtplib and imaplib are replaced by stubs; no test opens a socket."""

import email.utils
import imaplib
from email.message import EmailMessage
from types import SimpleNamespace

import aiosmtplib
import pytest

from sellbird.integrations import smtp_mail
from sellbird.integrations.mail_provider import MailIdentity
from sellbird.integrations.smtp_mail import ImapReadError, SmtpImapProvider
from sellbird.state import MAYBE_SENT_PREFIX
from tests.helpers.backend_channels import add_person, channel_config, channel_env, queue_email
from tests.helpers.db import actions, one

USER = "sam@sender.example"


def smtp_env(port=587, **extra):
    return SimpleNamespace(
        smtp_host="smtp.sender.example",
        smtp_port=port,
        smtp_username=USER,
        smtp_password="app-password-for-tests",
        imap_host="imap.sender.example",
        imap_port=993,
        **extra,
    )


def provider(port=587, **extra) -> SmtpImapProvider:
    return SmtpImapProvider(channel_config(), smtp_env(port, **extra))


@pytest.fixture
def outgoing(monkeypatch):
    """What would have been handed to the SMTP server."""
    sent: list[dict] = []
    failure: list[BaseException] = []

    async def send(msg, **kwargs):
        if failure:
            raise failure[0]
        sent.append({"msg": msg, **kwargs})

    monkeypatch.setattr(smtp_mail.aiosmtplib, "send", send)
    return SimpleNamespace(sent=sent, fail=failure.append)


# ── Sending ──


@pytest.mark.asyncio
async def test_a_new_email_is_built_and_handed_over_as_documented(outgoing):
    result = await provider().send_email(
        "pat@example.com",
        "A quick question",
        "Hi Pat, a short note.",
        headers=[("List-Unsubscribe", "<mailto:sam@sender.example?subject=stop>")],
    )

    [call] = outgoing.sent
    assert {k: v for k, v in call.items() if k != "msg"} == {
        "hostname": "smtp.sender.example",
        "port": 587,
        "username": USER,
        "password": "app-password-for-tests",
        "start_tls": True,
        "use_tls": False,
        "timeout": 30,
    }
    msg: EmailMessage = call["msg"]
    assert msg["To"] == "pat@example.com"
    assert msg["From"] == "Sam Sender <sam@sender.example>"
    assert msg["Subject"] == "A quick question"
    assert msg["List-Unsubscribe"] == "<mailto:sam@sender.example?subject=stop>"
    assert msg["Message-ID"].endswith("@sender.example>")
    assert msg["In-Reply-To"] is None and msg["References"] is None
    assert msg.get_content_type() == "text/plain"
    assert msg.get_content().strip() == "Hi Pat, a short note."
    # Bounces and replies are matched on the Message-ID that really went out.
    assert result.ok and result.message_id == msg["Message-ID"] == result.thread_ref


@pytest.mark.asyncio
async def test_a_reply_carries_the_thread_headers(outgoing):
    await provider().send_email(
        "pat@example.com", "Re: A quick question", "Tuesday works.", in_reply_to="<r1@example.com>"
    )
    msg = outgoing.sent[0]["msg"]
    assert msg["In-Reply-To"] == "<r1@example.com>" and msg["References"] == "<r1@example.com>"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "port,start_tls,use_tls", [(587, True, False), (465, False, True), (25, False, False)]
)
async def test_the_port_decides_the_encryption(outgoing, port, start_tls, use_tls):
    await provider(port).send_email("pat@example.com", "Hi", "Hello.")
    assert (outgoing.sent[0]["start_tls"], outgoing.sent[0]["use_tls"]) == (start_tls, use_tls)


@pytest.mark.asyncio
async def test_without_a_persona_address_it_sends_as_the_login(outgoing):
    p = SmtpImapProvider(SimpleNamespace(), smtp_env())
    result = await p.send_email("pat@example.com", "Hi", "Hello.")
    assert outgoing.sent[0]["msg"]["From"] == USER
    assert result.message_id.endswith("@sender.example>")


DEFINITE = [
    aiosmtplib.SMTPAuthenticationError(535, "5.7.8 bad credentials"),
    aiosmtplib.SMTPConnectError("connection refused"),
    aiosmtplib.SMTPConnectTimeoutError("timed out connecting"),
    aiosmtplib.SMTPHeloError(501, "bad helo"),
    aiosmtplib.SMTPNotSupported("STARTTLS not supported"),
    aiosmtplib.SMTPRecipientsRefused(
        [aiosmtplib.SMTPRecipientRefused(550, "no such user", "pat@example.com")]
    ),
    aiosmtplib.SMTPSenderRefused(553, "not allowed", USER),
    aiosmtplib.SMTPDataError(554, "rejected as spam"),
]
MAYBE_SENT = [
    aiosmtplib.SMTPServerDisconnected("connection lost after DATA"),
    aiosmtplib.SMTPReadTimeoutError("timed out waiting for the answer"),
    OSError("network is unreachable"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", DEFINITE, ids=lambda e: type(e).__name__)
async def test_a_refusal_is_a_definite_failure(outgoing, error):
    outgoing.fail(error)
    result = await provider().send_email("pat@example.com", "Hi", "Hello.")
    assert not result.ok and not result.uncertain and result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("error", MAYBE_SENT, ids=lambda e: type(e).__name__)
async def test_a_lost_connection_may_have_sent_it(outgoing, error):
    outgoing.fail(error)
    result = await provider().send_email("pat@example.com", "Hi", "Hello.")
    assert not result.ok and result.uncertain


# ── The outbox row after a send through SMTP ──


def _sender(state, smtp: SmtpImapProvider):
    from sellbird.agents.sender import Sender

    sender = Sender(brain=None, state=state, config=channel_config(), env=channel_env())
    sender.provider = smtp
    sender.send_pacing = False
    return sender


@pytest.mark.asyncio
async def test_a_sent_email_records_the_message_id_that_went_out(state, outgoing):
    pid = await add_person(state, "pat@example.com")
    item = await queue_email(state, pid, "pat@example.com")

    await _sender(state, provider())._drain_due()

    row = one(state, "SELECT * FROM outbox WHERE id = ?", (item,))
    assert row["status"] == "sent" and row["sent_at"]
    assert row["message_id"] == outgoing.sent[0]["msg"]["Message-ID"]
    assert one(state, "SELECT status FROM prospects WHERE id = ?", (pid,))["status"] == "contacted"
    assert len(actions(state, "email_sent")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,maybe_sent",
    [
        (aiosmtplib.SMTPRecipientsRefused([]), False),
        (aiosmtplib.SMTPServerDisconnected("connection lost"), True),
    ],
    ids=["refused", "disconnected"],
)
async def test_a_failed_send_leaves_a_failed_row_saying_whether_it_may_have_gone(
    state, outgoing, error, maybe_sent
):
    pid = await add_person(state, "pat@example.com")
    item = await queue_email(state, pid, "pat@example.com")
    outgoing.fail(error)

    await _sender(state, provider())._drain_due()

    row = one(state, "SELECT status, error, message_id FROM outbox WHERE id = ?", (item,))
    assert row["status"] == "failed"
    assert row["error"].startswith(MAYBE_SENT_PREFIX) is maybe_sent
    assert not row["message_id"]
    assert one(state, "SELECT status FROM prospects WHERE id = ?", (pid,))["status"] == "new"


# ── Reading ──


def raw_mail(
    sender="Pat Example <Pat@Example.com>",
    subject="Re: A quick question",
    body="Sounds good, Tuesday?",
    *,
    html=False,
    message_id="<r1@example.com>",
    in_reply_to="<m1@sender.example>",
    extra=(),
) -> bytes:
    msg = EmailMessage()
    if sender:
        msg["From"] = sender
    msg["To"] = USER
    msg["Subject"] = subject
    msg["Date"] = email.utils.format_datetime(email.utils.localtime())
    if message_id:
        msg["Message-ID"] = message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    for name, value in extra:
        msg[name] = value
    msg.set_content(body, subtype="html" if html else "plain")
    return msg.as_bytes()


class FakeImap:
    """imaplib.IMAP4_SSL as far as Sellbird uses it."""

    def __init__(self, messages=(), search="OK", login_error=None, bad_fetch=()):
        self.messages = list(messages)
        self.search_status = search
        self.login_error = login_error
        self.bad_fetch = set(bad_fetch)
        self.log: list[tuple] = []

    def __call__(self, host, port):
        self.log.append(("connect", host, port))
        return self

    def login(self, user, password):
        self.log.append(("login", user))
        if self.login_error:
            raise self.login_error

    def select(self, mailbox):
        self.log.append(("select", mailbox))
        return "OK", [b"1"]

    def search(self, charset, criterion):
        self.log.append(("search", criterion))
        ids = b" ".join(str(i + 1).encode() for i in range(len(self.messages)))
        return self.search_status, [ids]

    def fetch(self, msg_id, parts):
        self.log.append(("fetch", msg_id, parts))
        n = int(msg_id)
        if n in self.bad_fetch:
            return "NO", [None]
        return "OK", [(msg_id + b" (RFC822 {1}", self.messages[n - 1]), b")"]

    def logout(self):
        self.log.append(("logout",))


def imap(monkeypatch, fake: FakeImap) -> FakeImap:
    monkeypatch.setattr(smtp_mail.imaplib, "IMAP4_SSL", fake)
    return fake


@pytest.mark.asyncio
async def test_new_mail_is_read_from_the_inbox_and_parsed(monkeypatch):
    fake = imap(
        monkeypatch,
        FakeImap(
            [
                raw_mail(extra=[("Auto-Submitted", "auto-replied")]),
                raw_mail(
                    "Mail Delivery Subsystem <mailer-daemon@sender.example>",
                    "Undelivered Mail Returned to Sender",
                    "could not be delivered",
                    message_id="<b1@sender.example>",
                    in_reply_to="<m2@sender.example>",
                ),
            ]
        ),
    )

    reply, bounce = await provider().get_replies()

    assert fake.log[:4] == [
        ("connect", "imap.sender.example", 993),
        ("login", USER),
        ("select", "INBOX"),
        ("search", "UNSEEN"),
    ]
    assert fake.log[-1] == ("logout",)
    assert reply.from_email == "pat@example.com"  # lower-cased: a dedup key
    assert (reply.subject, reply.body.strip()) == ("Re: A quick question", "Sounds good, Tuesday?")
    assert reply.provider_id == reply.message_id == "<r1@example.com>"
    assert reply.in_reply_to == reply.thread_ref == "<m1@sender.example>"
    assert reply.headers == {"auto-submitted": "auto-replied"}
    assert not reply.is_bounce and reply.date
    assert bounce.is_bounce and bounce.in_reply_to == "<m2@sender.example>"


@pytest.mark.asyncio
async def test_odd_messages_are_read_as_well_as_they_can_be(monkeypatch):
    imap(
        monkeypatch,
        FakeImap(
            [
                raw_mail(sender=""),  # no sender: skipped
                raw_mail(body="<p>Yes, <b>call me</b></p>", html=True, message_id=""),
                raw_mail(body="x" * 6000, message_id="<long@example.com>"),
            ]
        ),
    )

    html, long = await provider().get_replies()

    assert "<" not in html.body and "call me" in html.body
    assert html.provider_id == "pat@example.com:Re: A quick question"  # no Message-ID
    assert len(long.body) == 5000


@pytest.mark.asyncio
async def test_only_the_newest_messages_up_to_the_limit_are_fetched(monkeypatch):
    fake = imap(
        monkeypatch, FakeImap([raw_mail(message_id=f"<r{i}@example.com>") for i in range(5)])
    )

    found = await provider().get_replies(limit=2)

    assert [m.message_id for m in found] == ["<r3@example.com>", "<r4@example.com>"]
    assert [e[1] for e in fake.log if e[0] == "fetch"] == [b"4", b"5"]
    assert all(e[2] == "(RFC822)" for e in fake.log if e[0] == "fetch")


@pytest.mark.asyncio
async def test_a_message_that_cannot_be_fetched_is_skipped_not_fatal(monkeypatch):
    imap(
        monkeypatch,
        FakeImap(
            [raw_mail(message_id="<a@example.com>"), raw_mail(message_id="<b@example.com>")],
            bad_fetch={1},
        ),
    )
    assert [m.message_id for m in await provider().get_replies()] == ["<b@example.com>"]


@pytest.mark.asyncio
async def test_a_failed_search_raises_and_still_logs_out(monkeypatch):
    fake = imap(monkeypatch, FakeImap([raw_mail()], search="NO"))
    with pytest.raises(ImapReadError, match=r"IMAP search for new mail failed \(NO\)"):
        await provider().get_replies()
    assert fake.log[-1] == ("logout",)


@pytest.mark.asyncio
async def test_an_unreachable_server_is_a_read_error(monkeypatch):
    def refuse(host, port):
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(smtp_mail.imaplib, "IMAP4_SSL", refuse)
    with pytest.raises(ImapReadError):
        await provider().get_replies()


@pytest.mark.asyncio
async def test_imap_uses_its_own_login_when_given(monkeypatch):
    fake = imap(monkeypatch, FakeImap([]))
    p = provider(imap_username="inbox@sender.example", imap_password="other")
    assert await p.get_replies() == []
    assert ("login", "inbox@sender.example") in fake.log


# ── Checking the connection ──


class FakeSmtp:
    def __init__(self, fail_login=None):
        self.fail_login = fail_login
        self.built: list[dict] = []
        self.log: list[str] = []

    def __call__(self, **kwargs):
        self.built.append(kwargs)
        return self

    async def connect(self):
        self.log.append("connect")

    async def login(self, user, password):
        self.log.append(f"login {user}")
        if self.fail_login:
            raise self.fail_login

    async def quit(self):
        self.log.append("quit")


@pytest.mark.asyncio
async def test_the_connection_check_reports_each_step(monkeypatch):
    smtp = FakeSmtp()
    monkeypatch.setattr(smtp_mail.aiosmtplib, "SMTP", smtp)
    fake_imap = imap(monkeypatch, FakeImap([]))

    assert await provider(465).test_connection() == (True, f"SMTP + IMAP connected as {USER}")
    assert smtp.built == [
        {
            "hostname": "smtp.sender.example",
            "port": 465,
            "start_tls": False,
            "use_tls": True,
            "timeout": 15,
        }
    ]
    assert smtp.log == ["connect", f"login {USER}", "quit"]
    assert ("login", USER) in fake_imap.log and fake_imap.log[-1] == ("logout",)

    monkeypatch.setattr(
        smtp_mail.aiosmtplib,
        "SMTP",
        FakeSmtp(aiosmtplib.SMTPAuthenticationError(535, "bad credentials")),
    )
    ok, detail = await provider().test_connection()
    assert not ok and detail.startswith("SMTP login failed:") and "bad credentials" in detail

    monkeypatch.setattr(smtp_mail.aiosmtplib, "SMTP", FakeSmtp())
    imap(monkeypatch, FakeImap(login_error=imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED]")))
    ok, detail = await provider().test_connection()
    assert not ok and detail.startswith("SMTP OK but IMAP login failed:")


@pytest.mark.asyncio
async def test_nothing_is_tried_without_settings(monkeypatch):
    smtp = FakeSmtp()
    monkeypatch.setattr(smtp_mail.aiosmtplib, "SMTP", smtp)
    p = SmtpImapProvider(channel_config(), SimpleNamespace())
    assert not p.is_configured()
    assert await p.test_connection() == (
        False,
        "SMTP_HOST / SMTP_USERNAME / SMTP_PASSWORD missing from .env",
    )
    assert smtp.built == []


def test_another_inbox_brings_its_own_server_settings():
    p = SmtpImapProvider(
        channel_config(),
        smtp_env(),
        identity=MailIdentity("team@other.example", "Team"),
        smtp=smtp_mail.SmtpSettings(
            host="smtp.other.example", username="team@other.example", password="pw", port=0
        ),
    )
    assert (p.smtp_host, p.smtp_port, p.imap_host, p.imap_port) == (
        "smtp.other.example",
        587,
        "smtp.other.example",
        993,
    )
