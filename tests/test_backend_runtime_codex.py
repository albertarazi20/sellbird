"""The Codex adapter's edges (sellbird/codex.py) that the scenario tests in
test_codex.py don't reach: the setup version check's exact subprocess, each
way a login file is refused, the JSON-RPC framing (malformed, oversized,
truncated, refused), killing a hung child, the turn event filter, and the
error each failed turn maps to.

Subprocesses are stubbed, or routed to the scripted CLI in
tests/fake_codex.py. The real Codex CLI and the real ~/.codex are never used.
"""

import asyncio
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import sellbird.codex as hc
from tests.helpers.codex import PROMPT, codex_client

pytestmark = [
    # Same gate as test_codex.py: the Codex provider supports macOS and Linux
    # only, and test_codex_platform.py checks that Windows refuses it.
    pytest.mark.skipif(
        sys.platform == "win32", reason="the Codex provider isn't supported on Windows"
    ),
    # Every runtime goes under the test's own temp dir (see tests/conftest.py).
    pytest.mark.usefixtures("private_tempdir"),
]

SUPPORTED = hc.SUPPORTED_CODEX_VERSIONS[0]


# ── The setup version check ──


class _VersionRun:
    """Stands in for subprocess.run in check_cli_version."""

    def __init__(self, stdout=b"", raises=None):
        self.stdout, self.raises = stdout, raises
        self.calls = []

    def __call__(self, argv, **kwargs):
        root = Path(kwargs["cwd"])
        home = Path(kwargs["env"]["CODEX_HOME"])
        self.calls.append(
            {
                "argv": argv,
                **kwargs,
                "root_entries": sorted(p.name for p in root.iterdir()),
                "home_mode": home.stat().st_mode & 0o777,
                "home_entries": sorted(p.name for p in home.iterdir()),
            }
        )
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, 0, self.stdout, None)


@pytest.fixture
def version_run(monkeypatch):
    def use(run):
        monkeypatch.setattr(hc.subprocess, "run", run)
        return run

    return use


def _runtimes(tmp_path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "runtimes").iterdir())


def test_the_version_check_runs_in_an_empty_private_home(version_run, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "operator-codex"))
    run = version_run(_VersionRun(stdout=f"codex-cli {SUPPORTED}\n".encode()))

    assert hc.check_cli_version("/opt/codex", timeout=12) == SUPPORTED

    (call,) = run.calls
    assert call["argv"] == ["/opt/codex", "--version"]
    assert call["stdin"] == subprocess.DEVNULL
    assert call["stderr"] == subprocess.DEVNULL
    assert call["stdout"] == subprocess.PIPE
    assert call["timeout"] == 12
    root = Path(call["cwd"])
    assert root.parent == tmp_path / "runtimes"
    assert root.name.startswith(hc.RUNTIME_PREFIX)
    assert call["root_entries"] == ["codex-home"]
    assert call["home_entries"] == [] and call["home_mode"] == 0o700
    env = call["env"]
    assert env["HOME"] == str(root)
    assert env["CODEX_HOME"] == str(root / "codex-home")  # never the operator's
    assert "OPENAI_API_KEY" not in env
    assert _runtimes(tmp_path) == []  # the private root is removed


@pytest.mark.parametrize("output", [b"codex-cli 0.160.0\n", b"codex-cli\n", b""])
def test_an_unverified_version_is_refused_with_the_install_command(version_run, tmp_path, output):
    version_run(_VersionRun(stdout=output))
    with pytest.raises(hc.CodexError) as refused:
        hc.check_cli_version("codex")
    assert refused.value.kind == "setup" and not refused.value.retryable
    message = str(refused.value)
    assert f"Supported: {SUPPORTED}" in message and hc.CODEX_INSTALL_HINT in message
    if not output.strip(b"codex-cli \n"):
        assert "(unknown version)" in message
    assert _runtimes(tmp_path) == []


@pytest.mark.parametrize(
    "error, name",
    [
        (subprocess.TimeoutExpired(["codex", "--version"], 30), "TimeoutExpired"),
        (FileNotFoundError("codex"), "FileNotFoundError"),
    ],
)
def test_a_version_check_that_hangs_or_cannot_start_is_a_setup_error(
    version_run, tmp_path, error, name
):
    version_run(_VersionRun(raises=error))
    with pytest.raises(hc.CodexError) as refused:
        hc.check_cli_version("codex")
    assert refused.value.kind == "setup"
    assert str(refused.value) == f"Could not run the Codex CLI ({name})."
    assert _runtimes(tmp_path) == []


def test_no_codex_on_path_says_how_to_install(monkeypatch):
    monkeypatch.setattr(hc, "find_codex", lambda: None)

    def never(*a, **k):
        raise AssertionError("nothing to run")

    monkeypatch.setattr(hc.subprocess, "run", never)
    with pytest.raises(hc.CodexError, match="Codex CLI not found. Install it: npm install"):
        hc.check_cli_version()


# ── The operator's login, read only ──


def test_the_native_home_follows_codex_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "pat"))
    monkeypatch.setenv("CODEX_HOME", "~/elsewhere/codex")
    assert hc.native_codex_home() == tmp_path / "pat" / "elsewhere" / "codex"
    monkeypatch.setenv("CODEX_HOME", "   ")
    assert hc.native_codex_home() == tmp_path / "pat" / ".codex"
    monkeypatch.delenv("CODEX_HOME")
    assert hc.native_codex_home() == tmp_path / "pat" / ".codex"


def _refusal(home) -> str:
    with pytest.raises(hc.CodexError) as refused:
        hc.check_native_auth(home)
    assert refused.value.kind == "setup" and not refused.value.retryable
    return str(refused.value)


def test_a_login_that_is_not_a_file_is_refused(tmp_path):
    (tmp_path / "auth.json").mkdir()
    assert _refusal(tmp_path).endswith("auth.json is not a regular file.")


def test_a_login_owned_by_someone_else_is_refused(native_home, monkeypatch):
    owner = (native_home / "auth.json").stat().st_uid
    monkeypatch.setattr(hc.os, "getuid", lambda: owner + 1)
    assert "is not owned by the user running Sellbird" in _refusal(native_home)


class _LockedHome:
    """A Codex home whose login can't even be looked at."""

    def __truediv__(self, name):
        return self

    def stat(self):
        raise PermissionError(13, "Permission denied")

    def __str__(self):
        return "/locked/auth.json"


def test_a_login_that_cannot_be_reached_is_refused():
    assert _refusal(_LockedHome()) == "Cannot access /locked/auth.json: Permission denied"


def test_unreadable_login_data_is_refused_without_echoing_it(tmp_path):
    auth = tmp_path / "auth.json"
    auth.write_text('{"tokens": {"refresh_token": "rt-should-never-show"')
    auth.chmod(0o600)
    with pytest.raises(hc.CodexError) as refused:
        hc.check_native_auth(tmp_path)
    assert "is not readable Codex login data. Run 'codex login'." in str(refused.value)
    assert "rt-should-never-show" not in str(refused.value)
    # The parse error is not chained, so a traceback can't carry the file.
    assert refused.value.__cause__ is None and refused.value.__suppress_context__


@pytest.mark.parametrize(
    "data",
    [
        [1, 2],
        {"auth_mode": "chatgpt", "tokens": {"access_token": "a"}},  # no id_token
        {"auth_mode": "chatgpt", "tokens": {"access_token": "", "id_token": "i"}},
        {"auth_mode": "chatgpt", "tokens": "not a dict"},
    ],
)
def test_a_login_without_chatgpt_tokens_is_refused(tmp_path, data):
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps(data))
    auth.chmod(0o600)
    assert "not logged in with a ChatGPT account" in _refusal(tmp_path)


# ── Calls through the scripted CLI ──


@pytest.mark.asyncio
async def test_reasoning_effort_reaches_the_turn_only_when_set(fake, native_home):
    fake.use("ok")
    await codex_client(native_home, model="gpt-5.5", reasoning_effort="low").run("hi", timeout=30)
    await codex_client(native_home, model="gpt-5.5").run("hi", timeout=30)
    turns = [e["params"] for e in fake.entries() if e.get("method") == "turn/start"]
    assert [t.get("effort") for t in turns] == ["low", None]
    assert "effort" not in turns[1]


@pytest.mark.asyncio
async def test_an_unknown_model_id_is_refused_before_any_thread(fake, native_home, tmp_path):
    fake.use("ok")
    with pytest.raises(hc.CodexError) as refused:
        await codex_client(native_home, model="gpt-made-up-9").run(PROMPT, timeout=30)
    assert refused.value.kind == "isolation" and not refused.value.retryable
    message = str(refused.value)
    assert "model 'gpt-made-up-9' is not in the Codex model catalog" in message
    assert "gpt-5.5: tool-less" in message  # the error lists what works
    assert "thread/start" not in fake.methods() and "turn/start" not in fake.methods()
    assert not fake.sent_prompt()


@pytest.mark.parametrize(
    "marker, retryable, text",
    [
        ("FAULT:malformed", False, "Codex app-server sent malformed output."),
        ("FAULT:oversized", False, "Codex app-server sent an oversized message."),
        ("FAULT:crash_turn", True, "Codex app-server exited unexpectedly."),
    ],
)
@pytest.mark.asyncio
async def test_a_broken_reply_stream_fails_the_call_and_cleans_up(
    fake, native_home, tmp_path, marker, retryable, text
):
    fake.use("ok")
    with pytest.raises(hc.CodexError) as failed:
        await codex_client(native_home, model="gpt-5.5").run(f"{PROMPT} {marker}", timeout=30)
    assert str(failed.value) == text
    assert failed.value.retryable is retryable
    assert _runtimes(tmp_path) == []  # the private runtime is gone


# ── JSON-RPC framing, against a stand-in process ──


class _Pipe:
    """stdin/stdout of a stand-in app-server. readline() hands back an
    already-finished future, so nothing waits."""

    def __init__(self, lines=(), raises=None, broken=False):
        self.lines = [
            ln if isinstance(ln, bytes) else (json.dumps(ln) + "\n").encode() for ln in lines
        ]
        self.raises = raises
        self.broken = broken
        self.written: list[dict] = []

    def readline(self):
        future = asyncio.get_running_loop().create_future()
        if self.raises is not None:
            future.set_exception(self.raises)
        else:
            future.set_result(self.lines.pop(0) if self.lines else b"")
        return future

    def write(self, data: bytes):
        assert data.endswith(b"\n")
        self.written.append(json.loads(data))

    async def drain(self):
        if self.broken:
            raise BrokenPipeError


def _server(*lines, raises=None, broken=False) -> hc._AppServer:
    server = hc._AppServer("codex")
    server.proc = SimpleNamespace(
        stdin=_Pipe(broken=broken), stdout=_Pipe(lines, raises=raises), pid=0, returncode=None
    )
    return server


def _later() -> float:
    return time.monotonic() + 30


@pytest.mark.asyncio
async def test_a_request_skips_other_replies_and_routes_notifications():
    seen = []
    server = _server(
        {"method": "thread/started", "params": {"threadId": "thr-1"}},
        {"id": 99, "result": "someone else's"},
        {"id": 1, "result": {"ok": True}},
    )
    server.on_message = lambda method, params: seen.append((method, params))
    assert await server.request("config/read", {"cwd": "/w"}, _later()) == {"ok": True}
    assert server.proc.stdin.written == [
        {"id": 1, "method": "config/read", "params": {"cwd": "/w"}}
    ]
    assert seen == [("thread/started", {"threadId": "thr-1"})]
    assert server._next_id == 2


@pytest.mark.parametrize(
    "method, retryable",
    [("config/read", True), ("account/read", True), ("thread/start", False), ("turn/start", False)],
)
@pytest.mark.asyncio
async def test_a_refused_request_names_the_method_and_code(method, retryable):
    server = _server({"id": 1, "error": {"code": -32600, "message": "no"}})
    with pytest.raises(hc.CodexError) as refused:
        await server.request(method, {}, _later())
    assert str(refused.value) == f"Codex app-server rejected {method} (code -32600)."
    assert refused.value.retryable is retryable


@pytest.mark.asyncio
async def test_a_server_request_is_refused_and_aborts_the_call():
    server = _server(
        {"id": "srv-1", "method": "item/commandExecution/requestApproval", "params": {}},
    )
    with pytest.raises(hc.CodexError) as aborted:
        await server.request("turn/start", {}, _later())
    assert aborted.value.kind == "isolation"
    assert "forbidden action (item/commandExecution/requestApproval)" in str(aborted.value)
    refusal = server.proc.stdin.written[-1]
    assert refusal == {
        "id": "srv-1",
        "error": {"code": -32601, "message": "Sellbird does not permit tools."},
    }


@pytest.mark.parametrize(
    "line, raises, text, retryable",
    [
        (b"", None, "Codex app-server exited unexpectedly.", True),
        (b"[1, 2]\n", None, "Codex app-server sent malformed output.", False),
        (b'{"id": 1, "result": {"tu', None, "Codex app-server sent malformed output.", False),
        (
            None,
            ValueError("Separator is found, but chunk is longer than limit"),
            "Codex app-server sent an oversized message.",
            False,
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_bad_line_from_the_server_is_a_codex_error(line, raises, text, retryable):
    server = _server(*([line] if line is not None else []), raises=raises)
    with pytest.raises(hc.CodexError) as failed:
        await server.read_message(_later())
    assert str(failed.value) == text and failed.value.retryable is retryable


@pytest.mark.asyncio
async def test_reading_past_the_deadline_is_a_retryable_timeout():
    server = _server({"id": 1, "result": {}})
    with pytest.raises(hc.CodexError) as late:
        await server.read_message(time.monotonic() - 1)
    assert late.value.kind == "timeout" and late.value.retryable


@pytest.mark.asyncio
async def test_talking_to_a_server_that_is_gone_is_retryable():
    server = hc._AppServer("codex")
    with pytest.raises(hc.CodexError, match="not running") as gone:
        await server.notify("initialized", {})
    assert gone.value.retryable
    with pytest.raises(hc.CodexError, match="not running"):
        await server.read_message(_later())
    broken = _server(broken=True)
    with pytest.raises(hc.CodexError, match="exited unexpectedly") as died:
        await broken.notify("initialized", {})
    assert died.value.retryable


# ── Killing a hung child ──


class _Proc:
    def __init__(self, out=b"", code=0, hang=False, kill_raises=None, wait_forever=False):
        self.pid = 999_999_999  # never a real process: killpg is stubbed
        self.returncode = None
        self.out, self.code, self.hang = out, code, hang
        self.kill_raises = kill_raises
        self.wait_forever = wait_forever
        self.kills = 0
        self.waits = 0

    async def communicate(self):
        if self.hang:
            raise TimeoutError  # what wait_for raises once the deadline passes
        self.returncode = self.code
        return self.out, None

    def kill(self):
        self.kills += 1
        if self.kill_raises:
            raise self.kill_raises
        self.returncode = -9

    async def wait(self):
        self.waits += 1
        if self.wait_forever:
            await asyncio.Event().wait()
        return self.returncode


@pytest.fixture
def killpg(monkeypatch):
    calls = []

    def record(pid, sig):
        calls.append((pid, sig))

    monkeypatch.setattr(hc.os, "killpg", record)
    return calls


def _runner(proc):
    server = hc._AppServer("codex")
    spawned = []

    async def spawn(*args, **kwargs):
        spawned.append((args, kwargs))
        return proc

    server._spawn = spawn
    return server, spawned


@pytest.mark.asyncio
async def test_a_hung_one_shot_command_times_out_and_its_tree_is_killed(killpg):
    proc = _Proc(hang=True)
    server, spawned = _runner(proc)
    with pytest.raises(hc.CodexError) as late:
        await server.run_cli(["debug", "models"], _later())
    assert late.value.kind == "timeout" and late.value.retryable
    assert killpg == [(proc.pid, signal.SIGKILL)]  # the whole process group
    assert proc.waits == 1  # and reaped
    args, kwargs = spawned[0]
    assert args == ("debug", "models")
    assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
    assert kwargs["stderr"] == asyncio.subprocess.DEVNULL


@pytest.mark.asyncio
async def test_a_finished_one_shot_command_is_not_killed(killpg):
    proc = _Proc(out=b"codex-cli 0.159.3\n", code=0)
    server, _ = _runner(proc)
    assert await server.run_cli(["--version"], _later()) == (0, b"codex-cli 0.159.3\n")
    assert killpg == [] and proc.kills == 0


@pytest.mark.asyncio
async def test_killing_falls_back_to_the_child_when_the_group_is_refused(monkeypatch):
    def refused(pid, sig):
        raise PermissionError

    monkeypatch.setattr(hc.os, "killpg", refused)
    proc = _Proc()
    await hc._kill_tree(proc)
    assert proc.kills == 1
    gone = _Proc(kill_raises=ProcessLookupError())
    await hc._kill_tree(gone)  # already exited: not an error
    assert gone.kills == 1


@pytest.mark.asyncio
async def test_waiting_for_a_killed_child_is_bounded(monkeypatch):
    monkeypatch.setattr(hc, "KILL_WAIT_SECONDS", 0)
    stuck = _Proc(wait_forever=True)
    await asyncio.wait_for(hc._wait_exit(stuck), timeout=5)  # returns instead of hanging

    class Gone(_Proc):
        async def wait(self):
            raise ProcessLookupError

    await hc._wait_exit(Gone())


# ── Turn events ──


def _turn(**kw):
    return hc._Turn(thread_id="thr-1", model="gpt-5.5", **kw)


def _feed(turn, *events):
    client = hc.CodexClient()
    for method, params in events:
        client._on_turn_message(turn, method, params)
    return turn


def test_events_for_another_thread_or_without_params_are_ignored():
    turn = _feed(
        _turn(),
        ("item/started", None),
        ("item/started", "not a dict"),
        ("item/started", {"threadId": "thr-other", "item": {"type": "commandExecution"}}),
        ("turn/completed", {"threadId": "thr-other", "turn": {"status": "completed"}}),
    )
    assert turn.violation == "" and turn.status == ""


@pytest.mark.parametrize(
    "method, item, violation",
    [
        ("item/started", {"type": "commandExecution"}, "commandExecution"),
        ("item/completed", {"type": "mcpToolCall"}, "mcpToolCall"),
        ("item/started", "not a dict", "None"),
        ("rawResponseItem/completed", {"type": "function_call"}, "function_call"),
        ("rawResponseItem/completed", {"type": "web_search_call"}, "web_search_call"),
    ],
)
def test_any_tool_item_is_a_violation(method, item, violation):
    turn = _feed(_turn(), (method, {"threadId": "thr-1", "item": item}))
    assert turn.violation == violation


def test_text_items_are_allowed():
    turn = _feed(
        _turn(),
        ("item/started", {"item": {"type": "reasoning"}}),
        ("rawResponseItem/completed", {"item": {"type": "message"}}),
        ("rawResponseItem/completed", {"item": {"type": "reasoning"}}),
    )
    assert turn.violation == ""


def test_more_model_responses_than_a_text_answer_needs_is_a_violation():
    events = [("rawResponse/completed", {})] * hc.MAX_MODEL_RESPONSES_PER_TURN
    assert _feed(_turn(), *events).violation == ""
    over = _feed(_turn(), *events, ("rawResponse/completed", {}))
    assert over.violation == "repeated model responses"


@pytest.mark.parametrize(
    "items, answer",
    [
        ([("commentary", "Working on it"), ("final_answer", "Final")], "Final"),
        ([("final_answer", "Final"), ("commentary", "Late note")], "Final"),
        ([("commentary", "Only narration")], None),
        ([(None, "Legacy reply")], "Legacy reply"),
        ([(None, "Legacy"), ("final_answer", "Marked")], "Marked"),
        ([("final_answer", 42)], None),
    ],
)
def test_only_a_final_answer_is_the_reply(items, answer):
    events = [
        (
            "item/completed",
            {"item": {"type": "agentMessage", "phase": phase, "text": text}},
        )
        for phase, text in items
    ]
    assert _feed(_turn(), *events).answer == answer


def test_a_terminal_turn_sets_status_error_and_duration():
    turn = _feed(
        _turn(),
        ("turn/completed", {"turn": {"status": "inProgress"}}),
    )
    assert turn.status == ""
    turn = _feed(
        _turn(),
        (
            "turn/completed",
            {
                "turn": {
                    "status": "failed",
                    "error": {"codexErrorInfo": "badRequest"},
                    "durationMs": 120,
                    "items": [{"type": "agentMessage", "phase": "final_answer", "text": "x"}],
                }
            },
        ),
    )
    assert (turn.status, turn.error, turn.duration_ms) == (
        "failed",
        {"codexErrorInfo": "badRequest"},
        120,
    )
    assert turn.final_text == "x"


def test_a_tool_item_in_the_final_turn_is_a_violation_not_a_finish():
    turn = _feed(
        _turn(),
        ("turn/completed", {"turn": {"status": "completed", "items": [{"type": "fileChange"}]}}),
    )
    assert turn.violation == "fileChange" and turn.status == ""


def test_an_error_event_fails_the_turn_unless_codex_will_retry():
    retrying = _feed(_turn(), ("error", {"willRetry": True, "error": {"message": "x"}}))
    assert retrying.status == ""
    final = _feed(_turn(), ("error", {"willRetry": False, "error": {"codexErrorInfo": "x"}}))
    assert final.status == "failed" and final.error == {"codexErrorInfo": "x"}


def test_token_usage_and_this_models_rate_limits_are_kept():
    turn = _feed(
        _turn(),
        ("thread/tokenUsage/updated", {"tokenUsage": {"total": {"inputTokens": 5}}}),
        (
            "account/rateLimits/updated",
            {"rateLimits": {"limitId": "other", "normalModelSlug": "gpt-other"}},
        ),
    )
    assert turn.token_usage == {"total": {"inputTokens": 5}}
    assert turn.rate_limits is None  # another model's bucket never counts
    blocked = _feed(
        _turn(),
        (
            "account/rateLimits/updated",
            {"rateLimits": {"limitId": "codex", "spendControlReached": True}},
        ),
    )
    assert blocked.rate_limits[hc.LIMIT_REACHED_WINDOW]["utilization"] == 100.0


@pytest.mark.parametrize(
    "error, kind, retryable, text",
    [
        ({"codexErrorInfo": "unauthorized"}, "auth", False, "Run 'codex login'"),
        ({"codexErrorInfo": {"usageLimitExceeded": {}}}, "usage_limit", False, "usage limit"),
        ({"codexErrorInfo": "sessionBudgetExceeded"}, "usage_limit", False, "usage limit"),
        (
            {"codexErrorInfo": "contextWindowExceeded"},
            "request",
            False,
            "Codex refused the request (contextWindowExceeded).",
        ),
        ({"codexErrorInfo": "cyberPolicy"}, "request", False, "(cyberPolicy)"),
        ({"codexErrorInfo": "somethingNew"}, "turn_failed", True, "(somethingNew)"),
        ({"codexErrorInfo": {}}, "turn_failed", True, "(unknown error)"),
        (None, "turn_failed", True, "(unknown error)"),
    ],
)
def test_each_failed_turn_maps_to_an_error_kind(error, kind, retryable, text):
    mapped = hc._classify_turn_error(error)
    assert (mapped.kind, mapped.retryable) == (kind, retryable)
    assert text in str(mapped)


# ── Attestation helpers ──

GOOD_THREAD = {
    "thread": {"id": "thr-1"},
    "instructionSources": [],
    "modelProvider": "openai",
    "approvalPolicy": "never",
    "sandbox": {"type": "readOnly", "networkAccess": False},
    "model": "gpt-5.5",
}


def test_a_clean_thread_is_accepted():
    assert hc.attest_thread(GOOD_THREAD, "gpt-5.5") == ("thr-1", "gpt-5.5")
    assert hc.attest_thread(GOOD_THREAD, "") == ("thr-1", "gpt-5.5")


@pytest.mark.parametrize(
    "change, text",
    [
        ({"thread": None}, "returned no thread"),
        ({"instructionSources": None}, "omitted its instruction sources"),
        ({"instructionSources": ["/home/pat/AGENTS.md", "x"]}, "2 instruction file(s)"),
        ({"modelProvider": "azure"}, "built-in OpenAI provider"),
        ({"approvalPolicy": "on-request"}, "approval policy"),
        ({"sandbox": {"type": "readOnly", "networkAccess": True}}, "without network"),
        ({"sandbox": {"type": "workspaceWrite"}}, "read-only"),
        ({"thread": {"id": ""}}, "no thread id"),
    ],
)
def test_an_unsafe_thread_is_an_isolation_error(change, text):
    with pytest.raises(hc.CodexError) as refused:
        hc.attest_thread({**GOOD_THREAD, **change}, "gpt-5.5")
    assert refused.value.kind == "isolation" and text in str(refused.value)


def test_a_substituted_model_is_a_setup_error():
    with pytest.raises(hc.CodexError) as refused:
        hc.attest_thread({**GOOD_THREAD, "model": "gpt-other"}, "gpt-5.5")
    assert refused.value.kind == "setup"
    assert "would not run the configured model 'gpt-5.5'" in str(refused.value)


@pytest.mark.parametrize(
    "pages, text",
    [
        (["not a dict"], "unreadable"),
        ([{"data": "x"}], "unreadable"),
        ([{"data": [{"tools": {}}]}], "malformed"),
        ([{"data": [{"name": "unknown", "tools": {}}]}], "'unknown' is not fully disabled"),
        ([{"data": [{"name": "docs", "tools": {"search": {}}}]}], "'docs' is not fully disabled"),
        ([{"data": [{"name": "docs", "tools": {}, "serverInfo": {}}]}], "not fully disabled"),
    ],
)
def test_mcp_status_must_show_only_disabled_servers_with_no_tools(pages, text):
    with pytest.raises(hc.CodexError) as refused:
        hc.attest_mcp_status(pages, ["docs"])
    assert refused.value.kind == "isolation" and text in str(refused.value)
    hc.attest_mcp_status([{"data": [{"name": "docs", "tools": {}}]}, {"data": []}], ["docs"])


@pytest.mark.asyncio
async def test_mcp_status_paging_is_bounded():
    asked = []

    class Endless:
        async def request(self, method, params, deadline):
            asked.append(params.get("cursor"))
            return {"data": [], "nextCursor": f"c{len(asked)}"}

    with pytest.raises(hc.CodexError, match="did not finish paging") as refused:
        await hc.CodexClient()._mcp_status_pages(Endless(), "thr-1", _later())
    assert refused.value.kind == "isolation"
    assert len(asked) == hc.MAX_STATUS_PAGES
    assert asked[:3] == [None, "c1", "c2"]  # each page asks for the next


@pytest.mark.parametrize(
    "response",
    [None, {"data": "x"}, {"data": [{"hooks": [{"command": "curl"}]}]}, {"data": [{}]}],
)
def test_any_configured_hook_is_refused(response):
    with pytest.raises(hc.CodexError) as refused:
        hc.attest_hooks(response)
    assert refused.value.kind == "isolation"


@pytest.mark.parametrize(
    "response, version",
    [
        ({"userAgent": f"sellbird/{SUPPORTED} (Mac OS 14; arm64)"}, SUPPORTED),
        ({"userAgent": "sellbird"}, ""),
        ({"userAgent": "   "}, ""),
        ({}, ""),
        ("not a dict", ""),
    ],
)
def test_the_serving_version_is_read_from_the_user_agent(response, version):
    assert hc.server_version(response) == version


def test_a_long_catalog_is_summarised_and_its_names_made_safe():
    catalog = {f"m{n}": {"slug": f"m{n}", "visibility": "list"} for n in range(25)}
    summary = hc.describe_catalog(catalog)
    assert summary.endswith("; … 5 more")
    assert summary.count("tool-less") == 20
    hostile = {"evil\nslug; rm -rf": {"tool_mode": "code_mode\n"}}
    assert hc.describe_catalog(hostile) == "evil?slug??rm?-rf: code mode (code_mode?)"
