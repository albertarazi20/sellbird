"""Texts through Twilio: the exact requests, each kind of answer, paging, and
the consent gate, checked against the rows it leaves in the database.

Twilio is an httpx.MockTransport or a recording fake; no text is ever sent."""

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
import pytest_asyncio

from sellbird import consent, texting
from sellbird.config import TextingConfig
from sellbird.integrations import twilio
from sellbird.integrations.twilio import TwilioClient, TwilioError
from tests.helpers.backend_channels import Recorder, add_person, route_httpx
from tests.helpers.db import actions, one, rows, setting

PHONE = "+13035550119"
NOON = datetime(2026, 3, 10, 18, 0, tzinfo=UTC)  # 11:00 in Denver
MESSAGES = "/2010-04-01/Accounts/ACtest/Messages.json"


def config(**texting_fields):
    return SimpleNamespace(
        texting=TextingConfig(enabled=True, **texting_fields),
        usage=SimpleNamespace(quiet_hours=SimpleNamespace(timezone="America/Denver")),
    )


def client(recorder: Recorder, **kw) -> TwilioClient:
    http = httpx.AsyncClient(transport=recorder.transport)
    return TwilioClient("ACtest", "token-for-tests", http=http, **kw)


def form(request: httpx.Request) -> dict:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


# ── The client ──


@pytest.mark.asyncio
async def test_a_text_is_a_form_post_with_basic_auth_from_the_messaging_service():
    recorder = Recorder(httpx.Response(201, json={"sid": "SM1", "status": "accepted"}))

    result = await client(recorder, messaging_service_sid="MGservice").send(PHONE, "Hello")

    [request] = recorder.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.twilio.com" + MESSAGES)
    expected = base64.b64encode(b"ACtest:token-for-tests").decode()
    assert request.headers["Authorization"] == f"Basic {expected}"
    assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert form(request) == {"To": PHONE, "Body": "Hello", "MessagingServiceSid": "MGservice"}
    assert result == {"sid": "SM1", "status": "accepted"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer,message",
    [
        (httpx.Response(401, json={"code": 20003, "message": "Authenticate"}), "401: Authenticate"),
        (httpx.Response(403, json={"message": "Permission denied"}), "403: Permission denied"),
        (httpx.Response(429, json={"message": "Too Many Requests"}), "429: Too Many Requests"),
        (httpx.Response(500, text="<html>error</html>"), "Twilio answered 500"),
        (httpx.Response(503, json=["unexpected"]), "Twilio answered 503"),
    ],
    ids=["401", "403", "429", "500", "503"],
)
async def test_a_refusal_is_a_twilio_error_naming_the_status(answer, message):
    with pytest.raises(TwilioError) as info:
        await client(Recorder(answer), from_number="+13035550100").send(PHONE, "Hello")
    assert str(info.value).startswith("Twilio answered") and message in str(info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
async def test_no_answer_is_a_twilio_error_without_details(failure):
    with pytest.raises(TwilioError, match=rf"could not be reached \({failure.__name__}\)"):
        await client(Recorder(failure), from_number="+13035550100").send(PHONE, "Hello")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer", [httpx.Response(201, text="not json"), httpx.Response(201, json=["x"])]
)
async def test_an_accepted_text_with_an_unreadable_answer_still_counts_as_queued(answer):
    assert await client(Recorder(answer), from_number="+1").send(PHONE, "Hi") == {
        "sid": "",
        "status": "queued",
    }


@pytest.mark.asyncio
async def test_without_an_injected_client_it_builds_one_with_a_timeout(monkeypatch):
    recorder = Recorder(httpx.Response(201, json={"sid": "SM1"}))
    built = route_httpx(monkeypatch, recorder.transport)

    tw = TwilioClient("ACtest", "token-for-tests", from_number="+13035550100")
    assert (await tw.send(PHONE, "Hello"))["sid"] == "SM1"
    assert built[0]["timeout"] == twilio.TIMEOUT_SECONDS
    assert form(recorder.requests[0])["From"] == "+13035550100"


def test_the_client_comes_from_the_environment_trimmed():
    tw = TwilioClient.from_env(
        {
            "TWILIO_ACCOUNT_SID": " ACabc ",
            "TWILIO_AUTH_TOKEN": " secret ",
            "TWILIO_MESSAGING_SERVICE_SID": " MGxyz ",
        }
    )
    assert (tw.account_sid, tw._auth, tw.messaging_service_sid, tw.from_number) == (
        "ACabc",
        ("ACabc", "secret"),
        "MGxyz",
        "",
    )
    assert TwilioClient.from_env({"TWILIO_ACCOUNT_SID": "xx", "TWILIO_AUTH_TOKEN": "t"}) is None


def inbound(sid, body, date, frm="+13035550119", direction="inbound"):
    return {"sid": sid, "from": frm, "body": body, "date_sent": date, "direction": direction}


@pytest.mark.asyncio
async def test_inbound_texts_are_asked_for_and_returned_oldest_first(monkeypatch):
    recorder = Recorder(
        {
            "messages": [
                inbound("SM3", "Later", "Tue, 10 Mar 2026 17:05:00 +0000"),
                inbound(
                    "SM2", "Sent by us", "Tue, 10 Mar 2026 17:01:00 +0000", direction="outbound-api"
                ),
                inbound("SM1", "Earlier", "Tue, 10 Mar 2026 10:00:00 -0700"),
            ]
        }
    )

    found = await client(recorder, from_number="+13035550100").inbound_since(
        datetime(2026, 3, 9, 12, 0)
    )

    [request] = recorder.requests
    assert request.method == "GET" and request.url.path == MESSAGES
    assert dict(request.url.params) == {
        "PageSize": "50",
        "To": "+13035550100",
        "DateSent>": "2026-03-09",
    }
    assert found == [
        {"sid": "SM1", "from": PHONE, "body": "Earlier", "at": "2026-03-10T17:00:00"},
        {"sid": "SM3", "from": PHONE, "body": "Later", "at": "2026-03-10T17:05:00"},
    ]


@pytest.mark.asyncio
async def test_an_unreadable_date_does_not_lose_the_text():
    recorder = Recorder({"messages": [inbound("SM1", "Hello", "yesterday-ish")]})
    [found] = await client(recorder).inbound_since()
    assert found["sid"] == "SM1" and found["at"]
    assert "To" not in recorder.requests[0].url.params


# ── Reading texts into the database ──


@pytest_asyncio.fixture
async def pat(state):
    return await add_person(state, "pat@example.com", phone="(303) 555-0119", status="contacted")


def _page(messages, next_uri=None):
    page = {"messages": messages, "next_page_uri": next_uri}
    return httpx.Response(200, json=page)


# inbound_since reads every page (Twilio lists newest first, so the older
# texts are on the next page) before read_inbound moves its marker past
# them, so a STOP there is seen. texting.read_inbound's docstring: "STOP
# opts the number out and cancels what was queued for it."
@pytest.mark.asyncio
async def test_a_stop_on_the_second_page_still_opts_the_number_out(state, pat):
    recorder = Recorder(
        _page(
            [inbound("SM9", "Thanks!", "Tue, 10 Mar 2026 17:05:00 +0000")],
            next_uri=MESSAGES + "?PageSize=50&Page=1&PageToken=PAtoken",
        ),
        _page([inbound("SM8", "STOP", "Tue, 10 Mar 2026 16:00:00 +0000")]),
    )

    report = await texting.read_inbound(state, config(), client=client(recorder))

    assert report == {"received": 2, "opted_out": 1}
    assert await state.phone_blocked(PHONE) == "opted_out"


@pytest.mark.asyncio
async def test_a_failed_read_keeps_the_marker_so_nothing_is_skipped(state, pat):
    await state.set_setting(texting.LAST_POLL_KEY, "2026-03-09T12:00:00")
    recorder = Recorder(httpx.Response(401, json={"message": "Authenticate"}))

    report = await texting.read_inbound(state, config(), client=client(recorder))

    assert report == {"received": 0, "opted_out": 0}
    assert setting(state, texting.LAST_POLL_KEY) == "2026-03-09T12:00:00"
    assert rows(state, "SELECT id FROM texts") == []
    # It asked from a day before the last look, so a late-arriving text is caught.
    assert recorder.requests[0].url.params["DateSent>"] == "2026-03-08"


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _first_look_days(before: datetime, after: datetime) -> set[str]:
    """The day a first read reaches back to, judged from either end of the
    call: both days, if midnight UTC passed while it ran."""
    back = timedelta(days=texting.FIRST_LOOK_DAYS)
    return {(at - back).strftime("%Y-%m-%d") for at in (before, after)}


@pytest.mark.asyncio
async def test_a_garbled_marker_reads_like_a_first_look(state):
    await state.set_setting(texting.LAST_POLL_KEY, "not a date")
    recorder = Recorder({"messages": []})

    before = _utcnow()
    await texting.read_inbound(state, config(), client=client(recorder))
    after = _utcnow()

    assert recorder.requests[0].url.params["DateSent>"] in _first_look_days(before, after)
    # The marker is now the ISO time this read began.
    marker = datetime.fromisoformat(setting(state, texting.LAST_POLL_KEY))
    assert before <= marker <= after and after - marker < timedelta(minutes=1)


# The first read asks from a set time back, never for the number's whole
# history (with a Messaging Service and no number, the whole account's).
@pytest.mark.asyncio
async def test_the_first_read_reaches_back_a_set_time_not_over_the_whole_history(state):
    recorder = Recorder({"messages": []})
    before = _utcnow()
    await texting.read_inbound(state, config(), client=client(recorder))
    after = _utcnow()
    assert recorder.requests[0].url.params["DateSent>"] in _first_look_days(before, after)


def _history(pages: int, stop_on: int):
    """Twilio's list of texts, newest first, one text a page, a STOP on page
    ``stop_on`` (counting from 1). Each page links to the next."""

    def answer(request: httpx.Request) -> httpx.Response:
        n = int(request.url.params.get("Page", "0"))
        body = "STOP" if n + 1 == stop_on else f"Thanks ({n + 1})"
        at = (datetime(2026, 3, 10, 17, 0, tzinfo=UTC) - timedelta(minutes=n)).strftime(
            "%a, %d %b %Y %H:%M:%S +0000"
        )
        more = MESSAGES + f"?PageSize=50&Page={n + 1}&PageToken=PA{n + 1}"
        return _page([inbound(f"SM{n + 1}", body, at)], more if n + 1 < pages else None)

    return answer


# A history longer than one look's 20 pages is read over two looks, the
# marker moving after each, so a STOP in it is still read before approved
# texts go out. docs/texting.md: "The check runs at the moment of sending,
# so a STOP that arrives after you approved a text still wins."
@pytest.mark.asyncio
async def test_a_25_page_history_is_read_over_two_looks_and_its_stop_still_wins(state, pat):
    await _yes(state, pat)
    text_id = await _approved_text(state, prospect_id=pat)
    recorder = Recorder(_history(25, stop_on=25))
    fake = FakeTwilio()

    first = await texting.read_inbound(state, config(), client=client(recorder))
    sent = await texting.send_approved(state, config(), client=fake, now=NOON)

    assert first == {"received": 20, "opted_out": 0}
    assert len(recorder.requests) == twilio.MAX_INBOUND_PAGES
    assert fake.sent == [] and sent["waiting"] == 1, "nothing goes out with texts unread"
    held = one(state, "SELECT status, error FROM texts WHERE id = ?", (text_id,))
    assert held["status"] == "approved" and "STOP may be among them" in held["error"]
    assert setting(state, texting.LAST_POLL_KEY) is None, "the marker never moved"

    second = await texting.read_inbound(state, config(), client=client(recorder))
    await texting.send_approved(state, config(), client=fake, now=NOON)

    assert second == {"received": 5, "opted_out": 1}
    assert recorder.requests[20].url.params["PageToken"] == "PA20", "it carried on"
    assert len(recorder.requests) == 25
    assert await state.phone_blocked(PHONE) == "opted_out"
    assert one(state, "SELECT status FROM texts WHERE id = ?", (text_id,))["status"] == "cancelled"
    assert fake.sent == []
    assert setting(state, texting.LAST_POLL_KEY), "the read finished, so the marker moved"
    assert len(rows(state, "SELECT id FROM texts WHERE direction = 'in'")) == 25


# A failed read holds approved texts: nothing is sent until a read succeeds.
@pytest.mark.asyncio
async def test_a_failed_read_holds_approved_texts_until_a_read_succeeds(state, pat):
    await _yes(state, pat)
    text_id = await _approved_text(state, prospect_id=pat)
    fake = FakeTwilio()

    refused = Recorder(httpx.Response(401, json={"message": "Authenticate"}))
    await texting.read_inbound(state, config(), client=client(refused))
    report = await texting.send_approved(state, config(), client=fake, now=NOON)

    assert fake.sent == [] and report["waiting"] == 1
    held = one(state, "SELECT status, error FROM texts WHERE id = ?", (text_id,))
    assert held["status"] == "approved" and "401" in held["error"]

    await texting.read_inbound(state, config(), client=client(Recorder({"messages": []})))
    assert (await texting.send_approved(state, config(), client=fake, now=NOON))["sent"] == 1
    sent = one(state, "SELECT status, provider_sid FROM texts WHERE id = ?", (text_id,))
    assert sent == {"status": "sent", "provider_sid": "SM1"} and len(fake.sent) == 1


@pytest.mark.asyncio
async def test_an_inbound_text_is_stored_against_the_person(state, pat):
    recorder = Recorder(
        {"messages": [inbound("SM1", "Do you do Saturdays?", "Tue, 10 Mar 2026 17:00:00 +0000")]}
    )

    await texting.read_inbound(state, config(), client=client(recorder))

    row = one(state, "SELECT * FROM texts WHERE provider_sid = 'SM1'")
    assert (row["prospect_id"], row["phone"], row["direction"], row["status"]) == (
        pat,
        PHONE,
        "in",
        "received",
    )
    assert row["body"] == "Do you do Saturdays?"
    granted = one(state, "SELECT * FROM consents WHERE phone = ?", (PHONE,))
    assert (granted["channel"], granted["status"], granted["source"]) == (
        "sms",
        "granted",
        "inbound_text",
    )


# ── The consent gate ──


class FakeTwilio:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def send(self, to, body):
        await asyncio.sleep(0)
        self.sent.append((to, body))
        return {"sid": f"SM{len(self.sent)}", "status": "queued"}


async def _yes(state, prospect_id, phone=PHONE):
    await state.add_consent(
        phone=phone,
        channel="sms",
        status="granted",
        prospect_id=prospect_id,
        source="form",
        evidence="Ticked the texts box on the quote form",
    )


async def _approved_text(state, prospect_id="", phone="", body="See you Saturday at 9:30.") -> str:
    drafted = await texting.draft(state, config(), prospect_id=prospect_id, phone=phone, body=body)
    assert drafted["success"], drafted
    assert await state.set_text_status(drafted["id"], "approved", only_from=("pending_review",))
    return drafted["id"]


@pytest.mark.asyncio
async def test_without_a_yes_nothing_is_even_drafted(state, pat):
    refused = await texting.draft(state, config(), prospect_id=pat, body="Hello")
    by_phone = await texting.draft(state, config(), phone="303-555-0119", body="Hello")

    assert refused["code"] == by_phone["code"] == consent.NO_CONSENT
    assert rows(state, "SELECT id FROM texts") == []
    assert actions(state, "text_drafted") == []


@pytest.mark.asyncio
async def test_a_sent_text_records_what_went_out(state, pat):
    await _yes(state, pat)
    text_id = await _approved_text(state, prospect_id=pat)
    fake = FakeTwilio()

    report = await texting.send_approved(state, config(), client=fake, now=NOON)

    assert report == {"sent": 1, "blocked": 0, "waiting": 0, "failed": 0}
    row = one(state, "SELECT * FROM texts WHERE id = ?", (text_id,))
    assert row["status"] == "sent" and row["provider_sid"] == "SM1" and row["sent_at"]
    assert row["body"] == fake.sent[0][1] == "See you Saturday at 9:30. Reply STOP to opt out."
    assert len(actions(state, "text_sent")) == 1


@pytest.mark.asyncio
async def test_a_yes_taken_back_after_approval_blocks_the_text(state, pat):
    await _yes(state, pat)
    text_id = await _approved_text(state, prospect_id=pat)
    await state.add_consent(
        phone=PHONE,
        channel="sms",
        status="revoked",
        prospect_id=pat,
        source="verbal",
        evidence="Asked on the phone not to be texted",
    )
    fake = FakeTwilio()

    report = await texting.send_approved(state, config(), client=fake, now=NOON)

    assert report["blocked"] == 1 and fake.sent == []
    row = one(state, "SELECT status, error FROM texts WHERE id = ?", (text_id,))
    assert row["status"] == "blocked" and "took back" in row["error"]
    assert len(actions(state, "text_blocked")) == 1


@pytest.mark.asyncio
async def test_an_email_opt_out_after_approval_blocks_the_text(state, pat):
    await _yes(state, pat)
    text_id = await _approved_text(state, prospect_id=pat)
    await state.update_prospect_status(pat, "opted_out")
    fake = FakeTwilio()

    await texting.send_approved(state, config(), client=fake, now=NOON)

    assert fake.sent == []
    assert one(state, "SELECT status FROM texts WHERE id = ?", (text_id,))["status"] == "blocked"


# A text drafted by phone number carries no prospect_id, and the gate still
# finds the person who owns that number, so someone who opted out of email
# is never texted. consent.py's docstring (item 2) and docs/texting.md:
# "Someone who opted out of email is not texted".
@pytest.mark.asyncio
async def test_a_text_drafted_by_number_never_reaches_someone_who_opted_out(state, pat):
    await _yes(state, pat)
    await state.update_prospect_status(pat, "opted_out")
    fake = FakeTwilio()

    drafted = await texting.draft(state, config(), phone="303-555-0119", body="Hello")
    await texting.send_approved(state, config(), client=fake, now=NOON)

    assert drafted["success"] is False and drafted["code"] == consent.OPTED_OUT
    assert rows(state, "SELECT id FROM texts") == []
    assert actions(state, "text_drafted") == []
    assert fake.sent == []


@pytest.mark.asyncio
async def test_only_approved_texts_are_sent(state, pat):
    await _yes(state, pat)
    waiting = {}
    for status in ("pending_review", "rejected", "cancelled", "blocked", "failed"):
        drafted = await texting.draft(state, config(), prospect_id=pat, body=f"Text {status}")
        await state.update_text(drafted["id"], status=status)
        waiting[drafted["id"]] = status
    approved = await _approved_text(state, prospect_id=pat, body="The approved one.")
    fake = FakeTwilio()

    await texting.send_approved(state, config(), client=fake, now=NOON)

    assert [body for _, body in fake.sent] == ["The approved one. Reply STOP to opt out."]
    for text_id, status in waiting.items():
        assert one(state, "SELECT status FROM texts WHERE id = ?", (text_id,))["status"] == status
    assert one(state, "SELECT status FROM texts WHERE id = ?", (approved,))["status"] == "sent"


@pytest.mark.asyncio
async def test_two_senders_at_once_send_a_text_once(state, pat):
    await _yes(state, pat)
    text_id = await _approved_text(state, prospect_id=pat)
    fake = FakeTwilio()

    await asyncio.gather(
        texting.send_approved(state, config(), client=fake, now=NOON),
        texting.send_approved(state, config(), client=fake, now=NOON),
    )

    assert len(fake.sent) == 1
    assert one(state, "SELECT status FROM texts WHERE id = ?", (text_id,))["status"] == "sent"


@pytest.mark.asyncio
async def test_a_cycle_reads_then_sends_and_does_nothing_when_off(state, pat, monkeypatch):
    await _yes(state, pat)
    text_id = await _approved_text(state, prospect_id=pat)
    calls = []

    class Twilio(FakeTwilio):
        async def inbound_since(self, since=None, limit=50):
            calls.append("read")
            return []

        async def send(self, to, body):
            calls.append("send")
            return await super().send(to, body)

    monkeypatch.setattr(texting.TwilioClient, "from_env", classmethod(lambda cls, *a: Twilio()))
    monkeypatch.setattr(consent, "datetime", _Noon)

    off = SimpleNamespace(texting=TextingConfig(enabled=False), usage=config().usage)
    assert await texting.tick(state, off) == {}
    assert calls == []
    assert one(state, "SELECT status FROM texts WHERE id = ?", (text_id,))["status"] == "approved"

    report = await texting.tick(state, config())
    assert calls == ["read", "send"]
    assert report == {
        "received": 0,
        "opted_out": 0,
        "sent": 1,
        "blocked": 0,
        "waiting": 0,
        "failed": 0,
    }
    assert one(state, "SELECT status FROM texts WHERE id = ?", (text_id,))["status"] == "sent"
    assert len(actions(state, "text_sent")) == 1


class _Noon(datetime):
    """The consent gate's clock, held at NOON so quiet hours don't decide the test."""

    @classmethod
    def now(cls, tz=None):
        return NOON if tz else NOON.replace(tzinfo=None)
