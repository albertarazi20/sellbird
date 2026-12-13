"""The smaller channel modules: the calendar placeholder, booking times for
short or unreadable send windows, and form notifications."""

import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from sellbird import form_mail
from sellbird.booking import booking_instruction
from sellbird.config import SendWindowConfig
from sellbird.integrations.calendar import CalendarClient

NOW = datetime(2026, 11, 2, 14, 0, tzinfo=UTC)  # a Monday afternoon


# ── Calendar (a placeholder until a real backend is wired in) ──


@pytest.mark.asyncio
async def test_the_calendar_offers_no_slots_and_books_nothing(caplog):
    caplog.set_level(logging.INFO, logger="sellbird.calendar")
    calendar = CalendarClient()

    assert await calendar.get_available_slots("2026-11-02/2026-11-09") == []
    assert await calendar.book_meeting("pat@example.com", {"start": "2026-11-03T15:00"}) is False
    assert await calendar.book_meeting("", {"start": "x"}) is False
    assert await calendar.book_meeting("pat@example.com", "tomorrow") is False  # not a slot
    assert "invalid arguments" in caplog.text and "not yet implemented" in caplog.text


# ── Booking times ──


def suggest_times(start="09:00", end="17:00", owner=""):
    # model_construct: a window that reached Sellbird without passing the
    # config's validation (an older file, a hand edit), as the code allows for.
    window = SendWindowConfig.model_construct(
        start=start, end=end, weekdays_only=True, recipient_timezone=True
    )
    return SimpleNamespace(
        product=SimpleNamespace(
            offer=SimpleNamespace(
                goal="book_call",
                booking_method="suggest_times",
                booking_url="",
                entry="",
                meeting_duration="20 minutes",
                meeting_owner=owner,
            )
        ),
        channels=SimpleNamespace(email=SimpleNamespace(send_window=window)),
        usage=SimpleNamespace(quiet_hours=SimpleNamespace(timezone="America/New_York")),
    )


def test_a_short_window_still_gets_times_inside_it():
    text = booking_instruction(suggest_times("09:00", "10:30"), NOW, "America/New_York")
    assert "9:30 AM" in text and "10:00 AM" in text
    assert "10:30 AM" not in text and "11:00 AM" not in text


def test_a_window_under_an_hour_offers_its_start():
    text = booking_instruction(suggest_times("09:00", "09:40"), NOW, "America/New_York")
    assert "9:00 AM" in text and "9:30 AM" not in text


@pytest.mark.parametrize(
    "start,end", [("late", "17:00"), ("17:00", "09:00"), (None, "noon")], ids=str
)
def test_an_unreadable_or_backwards_window_falls_back_to_office_hours(start, end):
    text = booking_instruction(suggest_times(start, end), NOW, "America/New_York")
    assert "10:00 AM" in text and "4:00 PM" in text  # an hour inside 09:00-17:00


def test_the_meeting_owner_and_length_are_named():
    text = booking_instruction(suggest_times(owner="Sam Sender"), NOW, "America/New_York")
    assert "The call is 20 minutes with Sam Sender." in text


def test_an_aware_time_is_read_on_the_recipients_clock():
    late_utc = datetime(2026, 11, 3, 3, 0, tzinfo=UTC)  # still Monday evening in New York
    text = booking_instruction(suggest_times(), late_utc, "America/New_York")
    assert "Tuesday, November 3" in text


# ── Form notifications ──


def inbound(*senders):
    return SimpleNamespace(inbound=SimpleNamespace(form_senders=list(senders)))


def test_a_blank_or_odd_sender_entry_matches_nothing():
    config = inbound("", "  ", "@forms.example.com", "notify@site.example")
    assert form_mail.listed_sender("bot@forms.example.com", config)
    assert form_mail.listed_sender("bot@eu.forms.example.com", config)
    assert form_mail.listed_sender("Notify@Site.example", config)
    assert not form_mail.listed_sender("other@site.example", config)
    assert not form_mail.listed_sender("", config)
    assert not form_mail.listed_sender("bot@notforms.example.com", config)


def test_a_name_field_holding_an_address_is_not_used_as_a_name():
    parsed = form_mail.parse(
        sender="notify@site.example",
        subject="New submission from Contact form",
        body="Name: pat@example.com\nEmail: pat@example.com\nMessage: Call me back please.",
    )
    assert parsed["email"] == "pat@example.com"
    assert parsed["name"] == ""
    assert parsed["message"] == "Call me back please."
