"""The Brain's Claude and Codex call paths, against a stubbed CLI.

What the CLI answers decides what Sellbird records: a call that returned
writes its usage rows, one that failed writes none, a logged-out CLI is not
retried, and a hung one is killed and reaped. Every usage claim here is read
back from the database with SQL. The real Claude and Codex CLIs never run,
and retry backoff is recorded, not slept.
"""

import asyncio
import json
import time
import uuid
from datetime import date

import pytest

import sellbird.brain as brain_mod
import sellbird.state as state_mod
from sellbird.brain import Brain
from sellbird.codex import CodexError, CodexResult
from sellbird.config import BrainConfig
from tests.helpers.backend_runtime import ClaudeExec, FakeClaude, result_json
from tests.helpers.db import count, one, rows, setting
from tests.helpers.system import hold_today, no_real_sleep

TODAY = date(2026, 12, 13)


@pytest.fixture
def sleeps(monkeypatch):
    return no_real_sleep(monkeypatch)


def _run(monkeypatch, *procs) -> ClaudeExec:
    started = ClaudeExec(*procs)
    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", started)
    return started


async def _usage_rows(state):
    return rows(state.db_path, "SELECT * FROM usage_events ORDER BY input_tokens")


@pytest.fixture(autouse=True)
def _held_day(monkeypatch):
    """The usage log's day is held on TODAY, so a count can't land on a day
    the test doesn't read."""
    hold_today(monkeypatch, state_mod, TODAY)


async def _claude_calls_today(state):
    row = one(
        state.db_path,
        "SELECT claude_calls, codex_calls FROM usage_log WHERE date = ?",
        (TODAY.isoformat(),),
    )
    return row


# ── Hung calls: killed, reaped, retried with backoff ──


@pytest.mark.asyncio
async def test_a_hung_call_is_killed_reaped_and_retried_with_doubling_backoff(
    state, monkeypatch, sleeps
):
    hung = [FakeClaude(hang=True) for _ in range(3)]
    started = _run(monkeypatch, *hung)
    timeouts = []
    real_wait_for = asyncio.wait_for

    async def spy_wait_for(aw, timeout):
        timeouts.append(timeout)
        return await real_wait_for(aw, timeout)

    monkeypatch.setattr(brain_mod.asyncio, "wait_for", spy_wait_for)

    assert await Brain(state).think("Prospect reply text", timeout=7) == ""

    assert len(started.calls) == 3  # one try plus DEFAULT_MAX_RETRIES
    assert timeouts == [7, 7, 7]  # the hard timeout guards every attempt
    assert [p.killed for p in hung] == [1, 1, 1]
    assert [p.waited for p in hung] == [1, 1, 1]  # each one reaped, not orphaned
    assert sleeps == [brain_mod.RETRY_BASE_DELAY, brain_mod.RETRY_BASE_DELAY * 2]
    # Each attempt had its own directory, removed once its child was gone.
    assert len({c["cwd"] for c in started.calls}) == 3
    assert not any(c["cwd"].exists() for c in started.calls)
    # Nothing came back, so nothing was counted.
    assert count(state.db_path, "usage_events") == 0
    assert count(state.db_path, "usage_log") == 0


@pytest.mark.asyncio
async def test_a_hung_call_that_recovers_returns_the_answer_and_counts_once(
    state, monkeypatch, sleeps
):
    ok = FakeClaude(stdout=result_json("Thanks, Pat", usage={"input_tokens": 9}))
    _run(monkeypatch, FakeClaude(hang=True), ok)
    assert await Brain(state).think("hi") == "Thanks, Pat"
    assert sleeps == [brain_mod.RETRY_BASE_DELAY]
    assert (await _claude_calls_today(state))["claude_calls"] == 1
    assert [r["input_tokens"] for r in await _usage_rows(state)] == [9]


class _AlreadyGone(FakeClaude):
    def kill(self):
        raise ProcessLookupError


@pytest.mark.asyncio
async def test_killing_a_process_that_already_exited_is_not_an_error(state, monkeypatch, sleeps):
    gone = [_AlreadyGone(hang=True) for _ in range(2)]
    started = _run(monkeypatch, *gone)
    assert await Brain(state).think("hi", max_retries=1) == ""
    assert len(started.calls) == 2


# ── Exit codes and error output ──


@pytest.mark.parametrize(
    "stderr",
    [
        "Error: Not logged in. Please run /login",
        "Please run `claude login` to continue",
        "Invalid API key · Fix external API key",
        "API Error: 401 Unauthorized",
    ],
)
@pytest.mark.asyncio
async def test_an_expired_login_is_not_retried_and_records_nothing(
    state, monkeypatch, sleeps, stderr
):
    started = _run(monkeypatch, FakeClaude(stderr=stderr.encode(), returncode=1))
    assert await Brain(state).think("hi") == ""
    assert len(started.calls) == 1  # retrying a logged-out CLI can't help
    assert sleeps == []
    assert count(state.db_path, "usage_events") == 0
    assert count(state.db_path, "usage_log") == 0


@pytest.mark.asyncio
async def test_a_transient_nonzero_exit_is_retried_until_it_answers(state, monkeypatch, sleeps):
    flaky = FakeClaude(stderr=b"API Error: 529 Overloaded", returncode=1)
    crash = FakeClaude(stderr=b"\xff\xfe garbled", returncode=137)
    ok = FakeClaude(stdout=result_json("recovered"))
    started = _run(monkeypatch, flaky, crash, ok)
    assert await Brain(state).think("hi") == "recovered"
    assert len(started.calls) == 3
    assert sleeps == [5.0, 10.0]
    assert (await _claude_calls_today(state))["claude_calls"] == 1


@pytest.mark.asyncio
async def test_retries_are_bounded_by_max_retries(state, monkeypatch, sleeps):
    procs = [FakeClaude(stderr=b"boom", returncode=1) for _ in range(5)]
    started = _run(monkeypatch, *procs)
    assert await Brain(state).think("hi", max_retries=0) == ""
    assert len(started.calls) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_a_reported_rate_limit_is_recorded_as_an_error_row_then_retried(
    state, monkeypatch, sleeps
):
    limited = FakeClaude(
        stdout=result_json(
            "API Error: Rate limit reached",
            is_error=True,
            session_id="sess-limit",
            usage={"input_tokens": 3, "output_tokens": 0},
        )
    )
    ok = FakeClaude(
        stdout=result_json(
            "Thanks for asking",
            session_id="sess-ok",
            usage={"input_tokens": 40, "output_tokens": 12},
            total_cost_usd=0.25,
        )
    )
    _run(monkeypatch, limited, ok)
    assert await Brain(state).think("hi", agent="handler", task="reply") == "Thanks for asking"

    recorded = await _usage_rows(state)
    assert [(r["session_id"], r["is_error"], r["input_tokens"]) for r in recorded] == [
        ("sess-limit", 1, 3),
        ("sess-ok", 0, 40),
    ]
    assert recorded[1]["cost_usd"] == 0.25
    # Both exits were calls on the subscription.
    assert (await _claude_calls_today(state))["claude_calls"] == 2


@pytest.mark.asyncio
async def test_an_error_result_on_every_attempt_is_never_returned_as_text(
    state, monkeypatch, sleeps
):
    procs = [FakeClaude(stdout=result_json("API Error: 429", is_error=True)) for _ in range(3)]
    _run(monkeypatch, *procs)
    assert await Brain(state).think("hi") == ""


@pytest.mark.parametrize(
    "stdout",
    [
        b"plain text from an older CLI",
        b'{"type": "result", "result": "cut off',  # truncated JSON
        b'{"type": "system", "result": "not the answer"}',
        b"[1, 2, 3]",
    ],
)
@pytest.mark.asyncio
async def test_output_that_is_not_a_result_object_falls_back_to_plain_text(
    state, monkeypatch, sleeps, stdout
):
    _run(monkeypatch, FakeClaude(stdout=stdout + b"\n"))
    assert await Brain(state).think("hi") == stdout.decode()
    # The call still counts against the subscription, but there are no
    # token numbers to record.
    assert (await _claude_calls_today(state))["claude_calls"] == 1
    assert count(state.db_path, "usage_events") == 0


@pytest.mark.asyncio
async def test_a_result_with_no_text_returns_empty(state, monkeypatch, sleeps):
    _run(monkeypatch, FakeClaude(stdout=result_json(None)))
    assert await Brain(state).think("hi") == ""


@pytest.mark.asyncio
async def test_a_missing_executable_at_spawn_is_not_retried(state, monkeypatch, sleeps):
    starts = []

    async def missing(*cmd, **kwargs):
        starts.append(cmd)
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", missing)
    assert await Brain(state).think("hi") == ""
    assert len(starts) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_an_unexpected_spawn_error_is_retried(state, monkeypatch, sleeps):
    starts = []

    async def flaky(*cmd, **kwargs):
        starts.append(cmd)
        if len(starts) == 1:
            raise OSError("too many open files")
        return FakeClaude(stdout=result_json("second time"))

    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", flaky)
    assert await Brain(state).think("hi") == "second time"
    assert len(starts) == 2


@pytest.mark.asyncio
async def test_a_broken_usage_ledger_never_loses_the_answer(state, monkeypatch, sleeps):
    _run(monkeypatch, FakeClaude(stdout=result_json("still here", usage={"input_tokens": 1})))

    async def broken(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(state, "increment_usage", broken)
    monkeypatch.setattr(state, "record_usage_event", broken)
    assert await Brain(state).think("hi") == "still here"


# ── The command each call runs ──


@pytest.mark.asyncio
async def test_a_uuid_session_is_passed_and_a_label_is_not(state, monkeypatch, sleeps):
    session = str(uuid.uuid4())
    started = _run(
        monkeypatch,
        FakeClaude(stdout=result_json("a")),
        FakeClaude(stdout=result_json("b")),
    )
    brain = Brain(state, BrainConfig(model="sonnet"))
    await brain.think("hi", session_id=session)
    await brain.think("hi", session_id="sellbird-writer-draft")

    first, second = (c["cmd"] for c in started.calls)
    assert first[first.index("--session-id") + 1] == session
    assert "--session-id" not in second
    assert "sellbird-writer-draft" not in " ".join(second)
    assert first[first.index("--model") + 1] == "sonnet"
    for call in started.calls:
        assert call["stdin"] == call["stdout"] == call["stderr"] == asyncio.subprocess.PIPE
        assert call["cwd_entries"] == []


# ── usage_events rows, read back with SQL ──


@pytest.mark.asyncio
async def test_each_model_in_a_call_gets_its_own_usage_row(state, monkeypatch, sleeps):
    payload = result_json(
        "draft",
        session_id="sess-1",
        duration_ms=1234,
        num_turns=2,
        modelUsage={
            "claude-sonnet-test": {
                "inputTokens": 100,
                "outputTokens": 20,
                "cacheReadInputTokens": 5,
                "cacheCreationInputTokens": 7,
                "costUSD": 0.5,
            },
            "claude-haiku-test": {"inputTokens": 30, "outputTokens": 2, "costUSD": 0.01},
            "not-a-model": "ignored",
        },
        usage={"input_tokens": 999},  # modelUsage wins: it includes subagents
    )
    _run(monkeypatch, FakeClaude(stdout=payload))
    assert await Brain(state).think("hi", agent="writer", task="draft_email") == "draft"

    recorded = rows(
        state.db_path,
        "SELECT agent, task, session_id, model, input_tokens, output_tokens, "
        "cache_read_tokens, cache_creation_tokens, cost_usd, duration_ms, num_turns, "
        "is_error, source, provider FROM usage_events ORDER BY model",
    )
    common = {
        "agent": "writer",
        "task": "draft_email",
        "session_id": "sess-1",
        "duration_ms": 1234,
        "num_turns": 2,
        "is_error": 0,
        "source": "result_json",
        "provider": "claude",
    }
    assert recorded == [
        {
            **common,
            "model": "claude-haiku-test",
            "input_tokens": 30,
            "output_tokens": 2,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "cost_usd": 0.01,
        },
        {
            **common,
            "model": "claude-sonnet-test",
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_tokens": 5,
            "cache_creation_tokens": 7,
            "cost_usd": 0.5,
        },
    ]
    assert (await _claude_calls_today(state))["claude_calls"] == 1


@pytest.mark.asyncio
async def test_flat_usage_is_one_row_and_the_label_names_the_agent(state, monkeypatch, sleeps):
    payload = result_json(
        "score",
        usage={
            "input_tokens": 11,
            "output_tokens": 3,
            "cache_read_input_tokens": 4,
            "cache_creation_input_tokens": 1,
        },
        total_cost_usd=0.02,
    )
    _run(monkeypatch, FakeClaude(stdout=payload))
    assert await Brain(state).think("hi", session_id="sellbird-scout-score") == "score"
    row = one(state.db_path, "SELECT * FROM usage_events")
    assert row["agent"] == "scout"
    assert row["task"] == "sellbird-scout-score"
    assert row["model"] == ""
    assert (row["input_tokens"], row["output_tokens"]) == (11, 3)
    assert (row["cache_read_tokens"], row["cache_creation_tokens"]) == (4, 1)
    assert row["cost_usd"] == 0.02
    assert row["session_id"] == ""
    assert count(state.db_path, "usage_events") == 1


@pytest.mark.asyncio
async def test_a_result_without_usage_writes_no_usage_row(state, monkeypatch, sleeps):
    _run(monkeypatch, FakeClaude(stdout=result_json("bare")))
    assert await Brain(state).think("hi") == "bare"
    assert count(state.db_path, "usage_events") == 0
    assert (await _claude_calls_today(state))["claude_calls"] == 1


@pytest.mark.asyncio
async def test_calls_on_one_day_share_one_usage_log_row(state, monkeypatch, sleeps):
    _run(monkeypatch, *[FakeClaude(stdout=result_json(str(n))) for n in range(3)])
    brain = Brain(state)
    for _ in range(3):
        await brain.think("hi")
    logged = rows(state.db_path, "SELECT date, claude_calls, codex_calls FROM usage_log")
    assert logged == [{"date": TODAY.isoformat(), "claude_calls": 3, "codex_calls": 0}]


# ── think_json ──


@pytest.mark.asyncio
async def test_think_json_asks_for_json_and_reads_it_from_prose(state, monkeypatch, sleeps):
    started = _run(
        monkeypatch,
        FakeClaude(stdout=result_json('Sure! Here it is: {"intent": "interested"} Hope it helps.')),
    )
    brain = Brain(state)
    assert await brain.think_json("Classify this reply") == {"intent": "interested"}
    assert brain.last_reply_empty is False
    assert started.procs == []


@pytest.mark.asyncio
async def test_think_json_tells_an_outage_from_a_bad_reply(state, monkeypatch, sleeps):
    _run(
        monkeypatch,
        FakeClaude(stdout=result_json("no json here")),
        FakeClaude(stderr=b"Not logged in", returncode=1),
    )
    brain = Brain(state)
    assert await brain.think_json("x") is None
    assert brain.last_reply_empty is False  # the model replied, badly
    assert await brain.think_json("x") is None
    assert brain.last_reply_empty is True  # no reply at all


@pytest.mark.parametrize(
    "text, expected",
    [
        ('```json\n{"a": 1}\n```', {"a": 1}),
        ("```\n[1, 2]\n```", [1, 2]),
        ('Answer: {"x": [1]} done', {"x": [1]}),
        ('Answer: [{"x": 1}, {"y": 2}] done', [{"x": 1}, {"y": 2}]),
        ("{not json}", None),
        ("", None),
    ],
)
def test_extract_json(text, expected):
    assert Brain._extract_json(text) == expected


def test_extract_json_keeps_the_outermost_array_around_a_single_object():
    """The docstring promises the outermost object or array. A one-item list
    in prose must stay a list: callers that expect a list (offer
    suggestions, scoring batches) otherwise lose the item."""
    assert Brain._extract_json('Here you go: [{"offer": "A free audit"}] Thanks.') == [
        {"offer": "A free audit"}
    ]


# ── Codex: what each outcome records ──


class _StubCodex:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def fingerprint(self):
        return ("stub",)

    async def run(self, prompt, timeout, skip_if=None):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _Quota:
    def __init__(self):
        self.invalidated = 0

    def invalidate(self):
        self.invalidated += 1

    async def get_utilization(self):
        return None


def _codex_brain(state, *outcomes):
    brain = Brain(state, BrainConfig(provider="codex", model="gpt-5.5"))
    brain.codex = _StubCodex(*outcomes)
    brain.quota = _Quota()
    return brain


@pytest.mark.asyncio
async def test_a_codex_call_writes_one_usage_row_with_zero_cost(state, monkeypatch, sleeps):
    result = CodexResult(
        text='{"intent": "interested"}',
        model="gpt-5.5",
        thread_id="thr-7",
        duration_ms=850,
        usage={
            "input_tokens": 1000,
            "output_tokens": 40,
            "cache_read_tokens": 200,
            "cache_creation_tokens": 0,
        },
    )
    brain = _codex_brain(state, result)
    assert await brain.think("hi", session_id="sellbird-handler-classify") == result.text

    row = one(state.db_path, "SELECT * FROM usage_events")
    assert {k: row[k] for k in row if k not in ("id", "created_at", "request_key")} == {
        "agent": "handler",
        "task": "sellbird-handler-classify",
        "session_id": "thr-7",
        "model": "gpt-5.5",
        "input_tokens": 1000,
        "output_tokens": 40,
        "cache_read_tokens": 200,
        "cache_creation_tokens": 0,
        "cost_usd": 0.0,  # ChatGPT plans aren't billed per token
        "duration_ms": 850,
        "num_turns": 1,
        "is_error": 0,
        "source": "codex_app_server",
        "provider": "codex",
    }
    calls = await _claude_calls_today(state)
    assert (calls["claude_calls"], calls["codex_calls"]) == (0, 1)


@pytest.mark.asyncio
async def test_a_codex_usage_limit_pauses_calls_and_records_until_when(state, sleeps):
    brain = _codex_brain(
        state, CodexError("Codex usage limit reached.", kind="usage_limit"), CodexResult(text="x")
    )
    before = time.time()
    assert await brain.think("one") == ""
    assert brain.quota.invalidated == 1  # the cached quota is stale now

    row = one(state.db_path, "SELECT value FROM settings WHERE key = 'brain_status'")
    status = json.loads(row["value"])
    assert status["provider"] == "codex" and status["status"] == "paused"
    assert status["kind"] == "usage_limit"
    assert status["until"] >= before + brain_mod.USAGE_LIMIT_PAUSE_SECONDS - 1
    # While paused: no runtime starts and the budget gate stays shut.
    assert await brain.think("two") == ""
    assert brain.codex.calls == 1
    assert await brain.is_within_budget(1000, max_percent=80) is False
    assert count(state.db_path, "usage_events") == 0
    assert count(state.db_path, "usage_log") == 0


@pytest.mark.parametrize("kind", ["setup", "auth", "isolation"])
@pytest.mark.asyncio
async def test_a_persistent_codex_failure_is_recorded_as_paused(state, sleeps, kind):
    brain = _codex_brain(state, CodexError(f"Codex {kind} problem.", kind=kind))
    assert await brain.think("hi") == ""
    row = one(state.db_path, "SELECT value FROM settings WHERE key = 'brain_status'")
    status = json.loads(row["value"])
    assert (status["status"], status["kind"], status["reason"]) == (
        "paused",
        kind,
        f"Codex {kind} problem.",
    )
    assert brain.paused_reason == f"Codex {kind} problem."


@pytest.mark.asyncio
async def test_a_codex_request_refusal_is_not_a_pause(state, sleeps):
    brain = _codex_brain(
        state,
        CodexError("Codex refused the request (badRequest).", kind="request"),
        CodexResult(text="next one works"),
    )
    assert await brain.think("one") == ""
    assert await brain.think("two") == "next one works"
    assert setting(state, "brain_status") is None


@pytest.mark.asyncio
async def test_a_codex_call_skipped_while_paused_records_nothing(state, sleeps):
    brain = _codex_brain(state, CodexError("paused", kind="paused"))
    assert await brain.think("hi") == ""
    assert count(state.db_path, "usage_events") == 0
    assert setting(state, "brain_status") is None


@pytest.mark.asyncio
async def test_the_codex_adapter_is_only_for_a_codex_brain(state):
    with pytest.raises(RuntimeError, match="not 'codex'"):
        Brain(state)._codex_client()


@pytest.mark.asyncio
async def test_an_unexpected_codex_preflight_error_names_only_its_type(state):
    brain = _codex_brain(state)

    async def boom():
        raise ValueError("secret detail")

    brain.codex.preflight = boom
    reason = await brain.preflight()
    assert reason == "Codex preflight failed unexpectedly (ValueError)."
    assert "secret" not in reason


# ── The budget gate ──


@pytest.mark.asyncio
async def test_claude_budget_uses_real_quota_then_falls_back_to_the_counter(state):
    brain = Brain(state)

    class Busy:
        async def get_utilization(self):
            return {"five_hour": {"utilization": 81.0, "resets_at": "soon"}}

    class Broken:
        async def get_utilization(self):
            raise OSError("keychain locked")

    brain.quota = Busy()
    assert await brain.is_within_budget(1000, max_percent=80) is False
    brain.quota = Broken()  # unreadable quota: the call counter decides
    assert await brain.is_within_budget(1, max_percent=80) is True
    await state.increment_usage()
    assert await brain.is_within_budget(1, max_percent=80) is False


@pytest.mark.asyncio
async def test_an_unreadable_usage_counter_reads_as_zero(state, monkeypatch):
    async def broken(provider="claude"):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(state, "get_usage_today", broken)
    assert await Brain(state).check_usage() == 0.0


def test_a_stored_status_that_is_not_an_object_reads_as_empty():
    assert brain_mod.parse_brain_status("") == {}
    assert brain_mod.parse_brain_status("{broken") == {}
    assert brain_mod.parse_brain_status("[1, 2]") == {}
    assert brain_mod.parse_brain_status('{"status": "ok"}') == {"status": "ok"}
