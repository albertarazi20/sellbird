"""Extra inboxes connected through a fake mailbox connection."""

from sellbird import mailboxes
from sellbird.integrations.mail_provider import MailProvider, SendResult


class Box(MailProvider):
    """A fake inbox that records what it sent."""

    def __init__(self, address, *, headers=True, configured=True):
        self.name = "fake"
        self.address = address
        self.carries_headers = headers
        self.configured = configured
        self.sent = []
        self.inbound = []
        self.read_fails = False
        self.confirmed = 0

    def is_configured(self):
        return self.configured

    async def send_email(self, to_email, subject, body, thread_ref="", in_reply_to="", **_):
        self.sent.append({"to": to_email, "subject": subject, "in_reply_to": in_reply_to})
        return SendResult(ok=True, message_id=f"<{self.address}-{len(self.sent)}>", thread_ref="t")

    async def get_replies(self, limit=50):
        if self.read_fails:
            raise RuntimeError("imap down")
        return self.inbound

    def confirm_read(self):
        self.confirmed += 1

    async def test_connection(self):
        return True, f"signed in as {self.address}"


async def add_inbox(store, address, **extra):
    mid = mailboxes._new_id()
    await store.add_mailbox(
        mailbox_id=mid, address=address, provider="fake", connection="fake", **extra
    )
    return mid
