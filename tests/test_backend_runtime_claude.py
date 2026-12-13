"""How Sellbird starts the Claude CLI (sellbird/claude_runtime.py): the exact
argv and environment of a call, and the ``--help`` probe that must pass
before any prompt is sent. The probe's subprocess is stubbed: the real CLI
never runs.
"""

import os
import subprocess
import uuid
from pathlib import Path

import pytest

from sellbird import claude_runtime
from sellbird.paths import PROJECT_ROOT

# The real functions, before conftest swaps in stand-ins for each test.
_REAL_PROBE_HELP = claude_runtime._probe_help
_REAL_FIND_CLAUDE = claude_runtime.find_claude

ISOLATION_ARGV = [
    "-p",
    "--output-format",
    "json",
    "--tools",
    "",
    "--strict-mcp-config",
    "--safe-mode",
    "--setting-sources",
    "",
    "--disable-slash-commands",
    "--no-session-persistence",
]


# PATH lookup needs an extension on Windows.
EXE_NAME = "claude.exe" if os.name == "nt" else "claude"


# ── The command ──


def test_the_command_is_print_mode_json_with_every_isolation_flag():
    assert claude_runtime.build_command("/opt/claude") == ["/opt/claude", *ISOLATION_ARGV]
    # Every flag the --help probe insists on is really passed.
    cmd = claude_runtime.build_command("claude")
    assert all(flag in cmd for flag in claude_runtime.REQUIRED_FLAGS)
    # The empty values mean "none": no tools, no settings files.
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--setting-sources") + 1] == ""
    assert "--dangerously-skip-permissions" not in cmd and "--bare" not in cmd


def test_model_and_a_uuid_session_are_appended():
    session = str(uuid.uuid4())
    cmd = claude_runtime.build_command("claude", "opus", session)
    assert cmd[-4:] == ["--model", "opus", "--session-id", session]


@pytest.mark.parametrize("label", ["sellbird-writer-draft", "not a uuid", "1234"])
def test_a_session_label_that_is_not_a_uuid_is_dropped(label):
    assert claude_runtime.build_command("claude", "", label) == ["claude", *ISOLATION_ARGV]


# ── The environment ──


def test_the_environment_drops_instruction_sources_and_keeps_login():
    base = {key: "set" for key in claude_runtime.STRIPPED_ENV}
    base |= {
        "PATH": "/usr/bin",
        "HOME": "/home/pat",
        "CLAUDE_CODE_OAUTH_TOKEN": "token-for-tests",
        "ANTHROPIC_API_KEY": "key-for-tests",
        "HTTPS_PROXY": "http://proxy.example:3128",
        "PWD": "/somewhere/else",
    }
    before = dict(base)
    env = claude_runtime.runtime_env("/tmp/sellbird-claude-x", base=base)
    assert base == before  # the caller's dict is not changed
    assert not set(claude_runtime.STRIPPED_ENV) & set(env)
    assert env["PWD"] == "/tmp/sellbird-claude-x"
    assert env["CLAUDE_CODE_SAFE_MODE"] == "1"
    for key in ("PATH", "HOME", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "HTTPS_PROXY"):
        assert env[key] == base[key]


def test_the_environment_defaults_to_the_process_environment(monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("SELLBIRD_TEST_MARKER", "kept")
    env = claude_runtime.runtime_env("/x")
    assert "CLAUDECODE" not in env
    assert env["SELLBIRD_TEST_MARKER"] == "kept"
    assert os.environ["CLAUDECODE"] == "1"  # only the child's copy changes


def test_each_call_directory_is_fresh_empty_outside_the_checkout_and_removed():
    with pytest.raises(RuntimeError):
        with claude_runtime.isolated_cwd() as cwd:
            path = Path(cwd)
            assert path.is_dir() and list(path.iterdir()) == []
            assert path.name.startswith("sellbird-claude-")
            assert PROJECT_ROOT.resolve() not in path.parents
            (path / "left-behind.txt").write_text("x")
            raise RuntimeError("the call failed")
    assert not path.exists()  # removed even when the call raised


# ── The --help probe ──


class _Run:
    """Stands in for subprocess.run: records the call, returns or raises."""

    def __init__(self, stdout="", stderr="", returncode=0, raises=None):
        self.stdout, self.stderr, self.returncode, self.raises = stdout, stderr, returncode, raises
        self.calls = []

    def __call__(self, argv, **kwargs):
        cwd = Path(kwargs["cwd"])
        self.calls.append(
            {"argv": argv, **kwargs, "cwd_entries": sorted(p.name for p in cwd.iterdir())}
        )
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


@pytest.fixture
def probe(monkeypatch):
    def use(run: _Run) -> _Run:
        monkeypatch.setattr(claude_runtime, "_probe_help", _REAL_PROBE_HELP)
        monkeypatch.setattr(claude_runtime.subprocess, "run", run)
        return run

    return use


def test_the_probe_runs_only_help_isolated_with_a_timeout(probe, monkeypatch):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/checkout")
    run = probe(_Run(stdout="Options:\n  --tools", stderr="  --safe-mode"))
    assert claude_runtime._probe_help("/opt/claude") == "Options:\n  --tools  --safe-mode"

    (call,) = run.calls
    assert call["argv"] == ["/opt/claude", "--help"]
    assert call["stdin"] == subprocess.DEVNULL  # never the operator's terminal
    assert call["capture_output"] is True
    assert call["timeout"] == claude_runtime.HELP_TIMEOUT_SECONDS
    assert call["cwd_entries"] == []
    assert call["env"]["PWD"] == call["cwd"]
    assert call["env"]["CLAUDE_CODE_SAFE_MODE"] == "1"
    assert "CLAUDE_PROJECT_DIR" not in call["env"]
    assert not Path(call["cwd"]).exists()


def test_a_probe_that_exits_nonzero_raises_whatever_it_printed(probe):
    probe(_Run(stdout="\n".join(claude_runtime.REQUIRED_FLAGS), returncode=2))
    with pytest.raises(subprocess.CalledProcessError):
        claude_runtime._probe_help("claude")


@pytest.mark.parametrize(
    "error, name",
    [
        (subprocess.TimeoutExpired(["claude", "--help"], 30), "TimeoutExpired"),
        (PermissionError("not executable"), "PermissionError"),
    ],
)
def test_a_probe_that_hangs_or_cannot_start_refuses_and_is_not_cached(probe, error, name):
    probe(_Run(raises=error))
    with pytest.raises(claude_runtime.ClaudeRuntimeError) as refused:
        claude_runtime.check_cli()
    message = str(refused.value)
    assert "Could not run 'claude --help'" in message and f"({name})" in message
    assert "Sellbird sends no prompt" in message
    assert claude_runtime._capable == {}


def test_a_missing_cli_says_how_to_install(monkeypatch):
    monkeypatch.setattr(claude_runtime, "find_claude", lambda env=None: None)
    with pytest.raises(claude_runtime.ClaudeRuntimeError, match="Claude CLI not found on PATH"):
        claude_runtime.check_cli()


def test_an_old_cli_is_told_exactly_which_flags_are_missing(monkeypatch):
    present = [f for f in claude_runtime.REQUIRED_FLAGS if f not in ("--safe-mode", "--tools")]
    monkeypatch.setattr(claude_runtime, "_probe_help", lambda exe: "  ".join(present))
    with pytest.raises(claude_runtime.ClaudeRuntimeError) as refused:
        claude_runtime.check_cli()
    message = str(refused.value)
    assert "lacks --safe-mode, --tools," in message
    assert "claude update" in message and "No prompt was sent." in message
    assert claude_runtime._capable == {}


@pytest.mark.parametrize(
    "help_text, missing",
    [
        ("--toolset --tools-legacy", ["--tools"]),
        ("---tools", ["--tools"]),
        ("--tools=", []),
        ("[--tools <names>]", []),
    ],
)
def test_a_flag_must_appear_as_a_whole_word(help_text, missing):
    others = "\n".join(f for f in claude_runtime.REQUIRED_FLAGS if f != "--tools")
    assert claude_runtime.missing_flags(f"{others}\n{help_text}") == missing


def test_a_passing_probe_is_cached_until_cleared(monkeypatch):
    probes = []

    def help_text(exe):
        probes.append(exe)
        return "\n".join(claude_runtime.REQUIRED_FLAGS)

    monkeypatch.setattr(claude_runtime, "_probe_help", help_text)
    assert claude_runtime.check_cli() == "claude"
    assert claude_runtime.check_cli() == "claude"
    assert probes == ["claude"]
    claude_runtime.clear_cache()
    claude_runtime.check_cli()
    assert probes == ["claude", "claude"]


# ── Finding the CLI ──


def test_find_claude_uses_the_path_it_is_given(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_runtime, "_PLATFORM", "linux")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / EXE_NAME
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    assert _REAL_FIND_CLAUDE({"PATH": str(bin_dir)}) == str(exe)
    assert _REAL_FIND_CLAUDE({"PATH": str(tmp_path / "empty")}) is None


def test_the_fingerprint_changes_when_the_cli_changes(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_runtime, "_PLATFORM", "linux")
    exe = tmp_path / EXE_NAME
    exe.write_text("v1")
    exe.chmod(0o755)
    env = {"PATH": str(tmp_path)}
    first = claude_runtime.fingerprint(env)
    assert first[0] == os.path.realpath(exe) and first[2] == 2
    exe.write_text("v2 longer")
    assert claude_runtime.fingerprint(env) != first
    assert claude_runtime.fingerprint({"PATH": str(tmp_path / "none")}) == ("", None, None)
