"""Texts through your own Twilio account.

Sellbird registers no numbers of its own: you connect the Twilio account that
already carries your number and its carrier registration (A2P 10DLC in the
US), and messages go out as you. Three values in ``.env``:

    TWILIO_ACCOUNT_SID=AC...
    TWILIO_AUTH_TOKEN=...
    TWILIO_FROM_NUMBER=+13035550100        # or TWILIO_MESSAGING_SERVICE_SID=MG...

Only two calls are made: send one message, and list messages that arrived.
Inbound texts are *polled*, not pushed, so nothing has to be reachable from
the internet: a locally running Sellbird reads them the same way it reads a
mailbox. Whether a text may be sent at all is not decided here; see
``sellbird.consent`` and ``sellbird.texting``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

HOST = "https://api.twilio.com"
API_VERSION = "/2010-04-01"
TIMEOUT_SECONDS = 15.0
# Pages of inbound texts read per look (``limit`` texts each). A longer list
# is read over several looks: the look stops here and says where the next one
# carries on (InboundBacklog), so no list is too long to finish, and the texts
# past the stop, a STOP among them, are never skipped.
MAX_INBOUND_PAGES = 20


class TwilioError(Exception):
    """Twilio refused, or could not be reached. The message is safe to show."""


class InboundBacklog(TwilioError):
    """More inbound texts than one look reads. ``messages`` are the ones read
    (the newest, oldest first); ``next_page`` is where the next look carries on."""

    def __init__(self, messages: list[dict], next_page: str):
        super().__init__(f"more than {MAX_INBOUND_PAGES} pages of texts to read")
        self.messages = messages
        self.next_page = next_page


class TwilioClient:
    def __init__(
        self,
        account_sid: str,
        auth_token: str,
        *,
        from_number: str = "",
        messaging_service_sid: str = "",
        http=None,
    ):
        self.account_sid = account_sid
        self._auth = (account_sid, auth_token)
        self.from_number = from_number
        self.messaging_service_sid = messaging_service_sid
        self._http = http

    @classmethod
    def from_env(cls, env=os.environ, http=None) -> TwilioClient | None:
        """A client from the environment, or None when Twilio isn't connected."""
        if connection_problem(env):
            return None
        return cls(
            env["TWILIO_ACCOUNT_SID"].strip(),
            env["TWILIO_AUTH_TOKEN"].strip(),
            from_number=env.get("TWILIO_FROM_NUMBER", "").strip(),
            messaging_service_sid=env.get("TWILIO_MESSAGING_SERVICE_SID", "").strip(),
            http=http,
        )

    def _path(self, name: str) -> str:
        return f"{API_VERSION}/Accounts/{self.account_sid}/{name}"

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        return await self._request_url(method, HOST + self._path(path), **kwargs)

    async def _request_url(self, method: str, url: str, **kwargs) -> dict:
        import httpx

        try:
            if self._http is not None:
                response = await self._http.request(method, url, auth=self._auth, **kwargs)
            else:
                async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
                    response = await client.request(method, url, auth=self._auth, **kwargs)
        except Exception as e:
            raise TwilioError(f"Twilio could not be reached ({type(e).__name__})") from e
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code >= 400:
            detail = str(data.get("message") or "").strip() if isinstance(data, dict) else ""
            raise TwilioError(
                f"Twilio answered {response.status_code}" + (f": {detail}" if detail else "")
            )
        return data if isinstance(data, dict) else {}

    async def send(self, to: str, body: str) -> dict:
        """Send one text. Returns {"sid", "status"}."""
        form = {"To": to, "Body": body}
        if self.messaging_service_sid:
            form["MessagingServiceSid"] = self.messaging_service_sid
        else:
            form["From"] = self.from_number
        data = await self._request("POST", "Messages.json", data=form)
        return {"sid": str(data.get("sid") or ""), "status": str(data.get("status") or "queued")}

    async def inbound_since(
        self, since: datetime | None = None, limit: int = 50, *, carry_on_from: str = ""
    ) -> list[dict]:
        """Texts people sent to your number, oldest first: {"sid", "from", "body", "at"}.
        Every page is read (``limit`` is only the page size), following
        Twilio's next_page_uri: it lists newest first, so the older texts,
        a STOP among them, are on the later pages. After MAX_INBOUND_PAGES it
        raises InboundBacklog with the texts read and where to carry on; pass
        that as ``carry_on_from`` to read the rest. Any other failure raises
        TwilioError rather than return part of the list."""
        own_list = self._path("Messages.json") + "?"
        if carry_on_from:
            if not carry_on_from.startswith(own_list):
                raise TwilioError("the next page of texts to read points somewhere unexpected")
            data = await self._request_url("GET", HOST + carry_on_from)
        else:
            params = {"PageSize": str(limit)}
            if self.from_number:
                params["To"] = self.from_number
            if since is not None:
                params["DateSent>"] = since.strftime("%Y-%m-%d")
            data = await self._request("GET", "Messages.json", params=params)
        listed: list[dict] = []
        for page in range(1, MAX_INBOUND_PAGES + 1):
            messages = data.get("messages")
            if not isinstance(messages, list):
                raise TwilioError(f"Twilio's page {page} of texts has no message list")
            listed.extend(m for m in messages if isinstance(m, dict))
            next_uri = str(data.get("next_page_uri") or "")
            if not next_uri:
                break
            # Only ever this account's own message list, on Twilio's host.
            if not next_uri.startswith(own_list):
                raise TwilioError("Twilio's next page of texts points somewhere unexpected")
            if page == MAX_INBOUND_PAGES:
                raise InboundBacklog(_inbound(listed), next_uri)
            data = await self._request_url("GET", HOST + next_uri)
        return _inbound(listed)


def _inbound(listed: list[dict]) -> list[dict]:
    """The texts people sent, from Twilio's listed messages, oldest first."""
    out = []
    for m in listed:
        if not str(m.get("direction") or "").startswith("inbound"):
            continue
        try:
            at = parsedate_to_datetime(m.get("date_sent") or m.get("date_created") or "")
            at = at.astimezone(UTC).replace(tzinfo=None)
        except (TypeError, ValueError):
            at = datetime.now(UTC).replace(tzinfo=None)
        out.append(
            {
                "sid": str(m.get("sid") or ""),
                "from": str(m.get("from") or ""),
                "body": str(m.get("body") or ""),
                "at": at.isoformat(),
            }
        )
    return sorted(out, key=lambda m: m["at"])


def connection_problem(env=os.environ) -> str:
    """Why Twilio can't be used yet, or '' when it is connected."""
    missing = [k for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN") if not env.get(k, "").strip()]
    if missing:
        return "not set in .env: " + ", ".join(missing)
    if not env.get("TWILIO_ACCOUNT_SID", "").strip().startswith("AC"):
        return "TWILIO_ACCOUNT_SID should start with AC"
    if not (
        env.get("TWILIO_FROM_NUMBER", "").strip()
        or env.get("TWILIO_MESSAGING_SERVICE_SID", "").strip()
    ):
        return "set TWILIO_FROM_NUMBER (your number) or TWILIO_MESSAGING_SERVICE_SID in .env"
    return ""
