"""Stand-ins for the AI runtime and agent-interface tests
(tests/test_backend_runtime*.py): a scripted Claude CLI process, a recorder
for the subprocess calls the Brain makes, and a local Sellbird the agent's
tools reach in-process. No real CLI ever runs. Sleeps are recorded, not
slept (tests/helpers/system.py)."""

import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import httpx


def result_json(text: str = "ok", **extra) -> bytes:
    """What ``claude -p --output-format json`` prints on success."""
    return json.dumps({"type": "result", "result": text, **extra}).encode()


class FakeClaude:
    """One Claude CLI process. It answers with scripted output, or hangs:
    a hung one raises TimeoutError from communicate(), which is what
    asyncio.wait_for raises once the timeout runs out."""

    def __init__(self, stdout=b"", stderr=b"", returncode=0, hang=False):
        self._stdout = stdout
        self._stderr = stderr
        self._returncode = returncode
        self.hang = hang
        self.pid = 4242
        self.returncode = None
        self.input = None
        self.killed = 0
        self.waited = 0

    async def communicate(self, data=None):
        self.input = data
        if self.hang:
            raise TimeoutError
        self.returncode = self._returncode
        return self._stdout, self._stderr

    def kill(self):
        self.killed += 1
        self.returncode = -9

    async def wait(self):
        self.waited += 1
        return self.returncode


def _entries(path: Path) -> list[str]:
    return sorted(p.name for p in path.iterdir())


class ClaudeExec:
    """Stands in for asyncio.create_subprocess_exec: records every start
    (argv, cwd, env, pipes, and what the cwd held) and hands out the next
    scripted process."""

    def __init__(self, *procs):
        self.procs = list(procs)
        self.calls: list[dict] = []

    async def __call__(self, *cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        entries = await asyncio.to_thread(_entries, cwd)
        self.calls.append(
            {
                "cmd": list(cmd),
                "cwd": cwd,
                "cwd_entries": entries,
                "env": dict(kwargs["env"]),
                "stdin": kwargs.get("stdin"),
                "stdout": kwargs.get("stdout"),
                "stderr": kwargs.get("stderr"),
            }
        )
        if not self.procs:
            raise AssertionError("Sellbird started more Claude processes than scripted")
        return self.procs.pop(0)


# ── A local Sellbird the agent's tools can reach ──


class AppTransport(httpx.AsyncBaseTransport):
    """Drives a dashboard app in-process and remembers each request."""

    def __init__(self, app=None):
        import sellbird.dashboard as dash

        self.inner = httpx.ASGITransport(app=app or dash.app)
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request):
        self.requests.append(request)
        return await self.inner.handle_async_request(request)


def workspace(root: Path) -> tuple[Path, str]:
    """A data folder with an agent token and a dashboard file. Returns the
    folder and the token."""
    import sellbird.dashboard as dash
    from sellbird import dashboard_instance
    from sellbird.dashboard_auth import load_or_create_token

    data = root / "data"
    data.mkdir(parents=True)
    token = load_or_create_token(data / "agent-token")
    dashboard_instance.write(data, host="127.0.0.1", port=5555, instance=dash.INSTANCE_ID)
    return data, token


async def local_sellbird(tmp_path: Path, monkeypatch) -> SimpleNamespace:
    """The dashboard app on a fresh database and a copy of the config
    template, with an MCP server whose client reaches it in-process. Nothing
    touches the checkout's data/ folder. The caller points
    dash.agent_token_store back at its default afterwards."""
    import sellbird.dashboard as dash
    from sellbird import mcp_server
    from sellbird.paths import PROJECT_ROOT
    from sellbird.state import StateManager

    data, token = workspace(tmp_path)
    db = data / "sellbird.db"
    config = tmp_path / "sellbird.yaml"
    shutil.copyfile(PROJECT_ROOT / "sellbird.yaml", config)
    monkeypatch.setattr(dash, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(dash, "DB_PATH", db)
    monkeypatch.setattr("sellbird.state.DB_PATH", db)
    monkeypatch.setattr(dash, "_resolve_config_file", lambda: config)
    state = StateManager(str(db))
    await state.init_db()
    dash.agent_token_store.configure(data / "agent-token")
    transport = AppTransport()
    client = mcp_server.CoreClient(data, transport=transport)
    return SimpleNamespace(
        state=state,
        db=db,
        data=data,
        config=config,
        token=token,
        client=client,
        transport=transport,
        server=mcp_server.build_server(lambda: client),
    )
