"""Shared test setup and fixtures.

Brain's Claude path checks the installed CLI's ``--help`` before sending a
prompt (sellbird/claude_runtime.py). Unit tests stub the subprocess itself, so
they also get a stand-in CLI here: found as plain ``claude``, with a help
text listing every isolation flag. Tests of the check itself override these,
and ``@pytest.mark.real_claude_cli`` tests use the real installed CLI. This
lives in tests/ only; the shipped package has no way to skip the check.

Fixtures more than one test module uses live here too; a module that needs
something different defines a fixture of the same name, which wins there.
Shared helpers that aren't fixtures are in tests/helpers/.
"""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

# An exported SELLBIRD_HOME (manual checks) must not move the home that
# sellbird.paths resolves at import, so drop it before any sellbird import.
# Tests that need it pass env= to resolve_home or use monkeypatch.
os.environ.pop("SELLBIRD_HOME", None)

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

import sellbird.codex as hc
import sellbird.dashboard as dash
import sellbird.home
import sellbird.humanize
from sellbird import claude_runtime, extensions
from sellbird.signals import seed_signal_catalog
from sellbird.state import StateManager
from tests.helpers.codex import FAKE, PROMPT, write_login
from tests.helpers.mailboxes import Box

FAKE_HELP = "\n".join(f"  {flag} <value>   test" for flag in claude_runtime.REQUIRED_FLAGS)
ORIGIN = "http://127.0.0.1:5555"
WEB_DIR = Path(__file__).resolve().parent.parent / "sellbird" / "web"


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_claude_cli: runs the installed Claude CLI (no stand-in)"
    )


@pytest.fixture(autouse=True)
def _private_dashboard_token(tmp_path_factory):
    """Never create or read the checkout's real data/dashboard-token."""
    dash.token_store.configure(tmp_path_factory.mktemp("token") / "dashboard-token")
    yield
    dash.token_store.configure(dash.TOKEN_FILE)


@pytest.fixture(autouse=True)
def _stand_in_claude_cli(request, monkeypatch):
    claude_runtime.clear_cache()
    if request.node.get_closest_marker("real_claude_cli"):
        yield
        claude_runtime.clear_cache()
        return
    monkeypatch.setattr(claude_runtime, "find_claude", lambda env=None: "claude")
    monkeypatch.setattr(claude_runtime, "_probe_help", lambda exe: FAKE_HELP)
    yield
    claude_runtime.clear_cache()


@pytest.fixture(autouse=True)
def _no_installed_humanizer(monkeypatch, tmp_path):
    """Tests never pick up the operator's real ~/.claude Humanizer skill."""
    monkeypatch.setattr(sellbird.humanize, "SKILL_PATH", tmp_path / "no-humanizer.md")


# Every CLI command seeds the home folder first (sellbird.home). Tests that
# call cli.main() would create the checkout's data/, so seeding is a no-op
# here; tests of seeding itself call the real function.
@pytest.fixture(autouse=True)
def _no_home_seeding(monkeypatch):
    monkeypatch.setattr(sellbird.home, "seed_home", lambda home, source: [])


# Hunter keys refused (401) are remembered for the life of the process; each
# test starts with none, so one test's refused key can't silence another's.
@pytest.fixture(autouse=True)
def _no_refused_hunter_keys(monkeypatch):
    from sellbird.integrations import email_finder

    monkeypatch.setattr(email_finder, "_hunter_refused_keys", set())


# ── The database ──


@pytest_asyncio.fixture
async def state():
    """A fresh, empty Sellbird database."""
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


# ── The dashboard ──


@pytest.fixture
def client(monkeypatch):
    """A dashboard bound to a throwaway database, used the way its own UI
    uses it: same origin, with the token (tests/test_dashboard_auth.py covers
    everyone else). ``client.db_path`` is that database."""
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "sellbird.db"
        monkeypatch.setattr(dash, "DB_PATH", db)
        monkeypatch.setattr(dash, "WEB_DIR", WEB_DIR)
        dash.token_store.configure(Path(tmp) / "data" / "dashboard-token")
        token = dash.token_store.get()
        with TestClient(
            dash.app, base_url=ORIGIN, headers={"Authorization": f"Bearer {token}"}
        ) as c:
            c.db_path = db
            yield c


@pytest.fixture
def agent(client, tmp_path):
    """The same dashboard as ``client``, called with the agent's token (a
    throwaway one)."""
    dash.agent_token_store.configure(tmp_path / "agent-token")
    token = dash.agent_token_store.get()
    asyncio.run(StateManager(str(client.db_path)).init_db())
    with TestClient(dash.app, base_url=ORIGIN, headers={"Authorization": f"Bearer {token}"}) as c:
        yield c
    dash.agent_token_store.configure(dash.AGENT_TOKEN_FILE)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Every file the dashboard writes (.env, database, pid, log, token)
    redirected into tmp_path, over a fresh database that knows the signal
    catalog (observations only accept known codes). No mailbox is connected,
    so the user sends by hand; tests that need Sellbird to be able to send
    set ``dash._sellbird_can_send`` back. Returns the database path and the
    dashboard token."""
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "sellbird.db"
    monkeypatch.setattr(dash, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(dash, "DB_PATH", db)
    monkeypatch.setattr(dash, "PID_FILE", tmp_path / "data" / "sellbird.pid")
    monkeypatch.setattr(dash, "LOG_FILE", tmp_path / "data" / "sellbird.log")
    dash.token_store.configure(tmp_path / "data" / "dashboard-token")
    monkeypatch.setattr(dash, "_sellbird_can_send", lambda: False)

    async def _init():
        state = StateManager(db_path=str(db))
        await state.init_db()
        await seed_signal_catalog(state)

    asyncio.run(_init())
    return {"db": db, "token": dash.token_store.get()}


@pytest.fixture
def env_client(env):
    """The dashboard set up by ``env``, called with its token from its own
    origin."""
    with TestClient(
        dash.app, base_url=ORIGIN, headers={"Authorization": f"Bearer {env['token']}"}
    ) as c:
        yield c


# ── Extra inboxes ──


@pytest.fixture
def boxes(monkeypatch):
    """Extra inboxes connected as 'fake': each address gets one Box."""
    made: dict[str, Box] = {}
    monkeypatch.setattr(extensions, "_REGISTRY", extensions.Registry())
    monkeypatch.setattr(extensions, "_LOADED", True)

    def build(row, *, config, env, secrets):
        return made.setdefault(row["address"], Box(row["address"]))

    extensions._REGISTRY.add_mailbox_connection("fake", build)
    return made


# ── The Codex adapter (tests/test_codex*.py) ──


@pytest.fixture
def private_tempdir(monkeypatch, tmp_path):
    """Runtimes go under this test's own temp dir, so leftover checks can't
    race other Sellbird processes sharing the system temp folder."""
    runtimes = tmp_path / "runtimes"
    runtimes.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(runtimes))


@pytest.fixture
def native_home(tmp_path):
    """The operator's own Codex home, with a ChatGPT login."""
    home = tmp_path / "native-codex"
    home.mkdir()
    write_login(home)
    return home


@pytest.fixture
def fake(monkeypatch, tmp_path):
    """Route the adapter's codex subprocesses to the scripted CLI
    (tests/fake_codex.py), per scenario."""
    real_exec = asyncio.create_subprocess_exec
    log_path = tmp_path / "fake.log"
    state = {"scenario": "ok"}

    async def exec_fake(program, *args, **kwargs):
        if program != "codex":  # e.g. taskkill: not the CLI under test
            return await real_exec(program, *args, **kwargs)
        return await real_exec(
            sys.executable, FAKE, state["scenario"], str(log_path), *args, **kwargs
        )

    monkeypatch.setattr(hc.asyncio, "create_subprocess_exec", exec_fake)

    class Fake:
        def use(self, scenario):
            state["scenario"] = scenario
            return self

        def entries(self):
            if not log_path.exists():
                return []
            return [json.loads(line) for line in log_path.read_text().splitlines()]

        def methods(self):
            return [e["method"] for e in self.entries() if "method" in e]

        def servers(self):
            return [e for e in self.entries() if e.get("cmd") == "app-server"]

        def sent_prompt(self):
            return PROMPT in log_path.read_text() if log_path.exists() else False

    return Fake()
