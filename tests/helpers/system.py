"""Stand-ins for the operating system in the backend tests: ``asyncio.sleep``
(nothing really sleeps, every delay asked for is recorded), file modes
(every mode set is recorded, on every OS) and the clock (held still, so a
day, a month or an age can't change between the code's read and the test's)."""

import asyncio
import os
from datetime import date, datetime

REAL_SLEEP = asyncio.sleep


def no_real_sleep(monkeypatch) -> list[float]:
    """Swap asyncio.sleep for a recorder. Returns the list each requested
    delay is appended to, a zero-length one included, so a backoff that
    works out to nothing still shows. Every call yields to the event loop
    once, as a real sleep would, then returns at once."""
    delays: list[float] = []

    async def fake_sleep(delay, result=None):
        delays.append(delay)
        await REAL_SLEEP(0)
        return result

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return delays


def record_chmod(monkeypatch) -> list[tuple[str, int]]:
    """Every os.chmod (Path.chmod included) as (path, mode), on every OS.
    The real call still happens: on Windows it only sets or clears the
    read-only flag, so a test checks the real mode only where POSIX keeps it."""
    real = os.chmod
    calls: list[tuple[str, int]] = []

    def chmod(path, mode, *args, **kwargs):
        calls.append((os.fspath(path), mode))
        return real(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod)
    return calls


def posix_os(monkeypatch, module) -> list[int]:
    """``module`` sees a POSIX ``os``, so it takes the branch that makes a
    file owner-only even on Windows. Each mode it sets through os.fchmod or
    os.chmod is recorded, and reaches the real file only where the system
    keeps POSIX modes. Everything else is the real ``os``. Returns the
    recorded modes."""
    real = os
    modes: list[int] = []

    class PosixOs:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(real, attr)

        def fchmod(self, fd, mode):
            modes.append(mode)
            if real.name == "posix":
                real.fchmod(fd, mode)

        def chmod(self, path, mode, *args, **kwargs):
            modes.append(mode)
            if real.name == "posix":
                real.chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(module, "os", PosixOs())
    return modes


def hold_today(monkeypatch, module, day: date) -> date:
    """``date.today()`` in ``module`` answers ``day``. Every other use of
    ``date`` there (constructing one, fromisoformat) is the real thing."""

    class HeldDate(date):
        @classmethod
        def today(cls):
            return day

    monkeypatch.setattr(module, "date", HeldDate)
    return day


def hold_now(monkeypatch, module, when: datetime) -> datetime:
    """``datetime.now()`` in ``module`` answers ``when`` (an aware time): in
    the zone asked for, or as local wall-clock time when none is, as the real
    one does. Every other use of ``datetime`` there is the real thing."""
    assert when.tzinfo is not None, "hold an aware time"

    class HeldDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return when.astimezone(tz) if tz else when.astimezone().replace(tzinfo=None)

    monkeypatch.setattr(module, "datetime", HeldDatetime)
    return when
