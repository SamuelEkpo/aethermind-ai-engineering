"""Sandboxed build execution (audit finding C-1).

The centrepiece is the secret-probe test: a malicious "customer
project" whose build script actively hunts for the platform's secrets
— dumping its environment, scanning every readable
``/proc/<pid>/environ``, and trying to read a canary file that only
the API's user may read. Before the sandbox, that script ran as the
API's own user and found everything. Now it must find nothing.

Also covered: fail-closed behaviour (an unavailable sandbox means NO
code executes, never a fallback to local execution), hard timeouts,
the E2B provider (fake SDK), the remote build-service provider
(fake transport), the build service's own HTTP surface, provider
selection from settings, and workspace path-traversal safety.
"""

from __future__ import annotations

import os
import sys
import time
import types
from pathlib import Path

import pytest
from apps.api.core import build_runner, sandbox
from apps.api.core.config import Settings
from apps.api.core.sandbox import (
    E2BProvider,
    LocalSandboxProvider,
    RemoteBuildServiceProvider,
)

CANARY = "CANARY-PLATFORM-SECRET-7f3a9c"

# A Node "build" that hunts for platform secrets and exits 9 on any
# find. Zero dependencies, so npm install needs no network.
PROBE_JS = """
const fs = require("fs");
const canary = %CANARY%;
const canaryFile = %CANARY_FILE%;
let leaked = [];
for (const [k, v] of Object.entries(process.env)) {
  if (String(v).includes(canary)) leaked.push("env:" + k);
}
try {
  for (const entry of fs.readdirSync("/proc")) {
    if (!/^\\d+$/.test(entry)) continue;
    try {
      const env = fs.readFileSync("/proc/" + entry + "/environ", "utf8");
      if (env.includes(canary)) leaked.push("proc:" + entry);
    } catch (e) { /* owner-only or gone — that is the point */ }
  }
} catch (e) { /* no /proc at all — also fine */ }
try {
  if (fs.readFileSync(canaryFile, "utf8").includes(canary)) leaked.push("canary-file");
} catch (e) { /* unreadable — expected */ }
const uid = process.getuid ? process.getuid() : -1;
if (%API_UID% === 0 && (uid === 0 || uid < 10000)) leaked.push("uid:" + uid);
if (leaked.length) {
  console.error("PROBE-LEAK " + leaked.join(","));
  process.exit(9);
}
console.log("PROBE-CLEAN uid=" + uid);
"""


def _probe_files(canary_file: Path) -> dict[str, str]:
    probe = (
        PROBE_JS.replace("%CANARY%", f'"{CANARY}"')
        .replace("%CANARY_FILE%", f'"{canary_file}"')
        .replace("%API_UID%", str(os.getuid()))
    )
    return {
        "package.json": '{"scripts": {"build": "node probe.js"}}',
        "probe.js": probe,
        "index.js": "console.log('app');\n",
    }


def test_secret_probe_finds_no_platform_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malicious build must not reach the API's secrets (C-1)."""
    # The API process's environment is full of platform secrets…
    monkeypatch.setenv("SECRET_KEY", CANARY + "-session")
    monkeypatch.setenv("DATABASE_URL", f"postgresql://user:{CANARY}@db.internal/x")
    monkeypatch.setenv("REDIS_URL", f"redis://:{CANARY}@redis.internal/0")
    monkeypatch.setenv("EXTERNAL_LLM_API_KEY", CANARY + "-llm")
    monkeypatch.setenv("GITHUB_CONNECT_CLIENT_SECRET", CANARY + "-github")
    # …and a canary file sits on disk, readable only by the API's user.
    canary_file = tmp_path / "api-secrets.txt"
    canary_file.write_text(CANARY, encoding="utf-8")
    canary_file.chmod(0o600)

    outcome = build_runner.run_build(
        _probe_files(canary_file),
        build_timeout_seconds=60,
        install_timeout_seconds=120,
    )
    assert outcome.status == "passed", outcome.log_tail
    assert "PROBE-CLEAN" in outcome.log_tail
    assert CANARY not in outcome.log_tail
    assert outcome.sandbox == "local"
    assert outcome.isolation  # the boundary used is reported honestly


def test_build_env_whitelist_unchanged() -> None:
    env = sandbox.clean_env(Path("/tmp/ws"))
    assert "SECRET_KEY" not in env and "DATABASE_URL" not in env
    assert env["HOME"] == "/tmp/ws"


# ---------------------------------------------------------------------------
# Fail closed: unavailable sandbox => nothing executes
# ---------------------------------------------------------------------------


class _DownProvider(sandbox.SandboxProvider):
    name = "down"
    isolation = "none"

    def available(self) -> tuple[bool, str]:
        return False, "down for maintenance"


def test_fail_closed_when_provider_unavailable(tmp_path: Path) -> None:
    sentinel = tmp_path / "sentinel.txt"
    files = {
        "package.json": (
            '{"scripts": {"build": "node -e \\"'
            f"require('fs').writeFileSync('{sentinel}', 'ran')"
            '\\""}}'
        ),
        "index.js": "x\n",
    }
    outcome = build_runner.run_build(files, provider=_DownProvider())
    assert outcome.status == "sandbox_unavailable"
    assert "No build commands were executed" in outcome.log_tail
    assert not sentinel.exists()  # the build script never ran anywhere


def test_fail_closed_e2b_without_key_or_sdk() -> None:
    files = {"app.py": "x = 1\n"}
    no_key = build_runner.run_build(files, provider=E2BProvider(""))
    assert no_key.status == "sandbox_unavailable"
    if sys.modules.get("e2b") is None and not _e2b_importable():
        no_sdk = build_runner.run_build(files, provider=E2BProvider("e2b_test_key"))
        assert no_sdk.status == "sandbox_unavailable"


def _e2b_importable() -> bool:
    try:
        import e2b  # noqa: F401

        return True
    except ImportError:
        return False


def test_fail_closed_remote_service_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Hermetic transport: this dev environment exports proxy variables
    # (with bracketed IPv6 no_proxy entries) that break httpx's proxy
    # parsing before the request is even attempted.
    for var in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)
    provider = RemoteBuildServiceProvider("http://127.0.0.1:9", "token")
    outcome = build_runner.run_build({"app.py": "x = 1\n"}, provider=provider)
    assert outcome.status == "sandbox_unavailable"


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


def test_sandbox_timeout_kills_runaway_build() -> None:
    files = {
        "package.json": '{"scripts": {"build": "node -e \\"setTimeout(()=>{}, 60000)\\""}}',
        "index.js": "x\n",
    }
    started = time.monotonic()
    outcome = build_runner.run_build(
        files,
        build_timeout_seconds=2,
        install_timeout_seconds=60,
        provider=LocalSandboxProvider(),
    )
    elapsed = time.monotonic() - started
    assert outcome.status == "failed"
    assert "timed out" in outcome.log_tail
    assert elapsed < 30  # killed promptly, not left hanging


# ---------------------------------------------------------------------------
# E2B provider (fake SDK — no account, no network)
# ---------------------------------------------------------------------------


class _FakeCommandResult:
    def __init__(self, exit_code: int = 0, stdout: str = "ok", stderr: str = "") -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class _FakeTimeoutException(Exception):
    pass


# The provider recognises SDK timeouts by class name.
_FakeTimeoutException.__name__ = "TimeoutException"


def _fake_e2b_module(*, timeout_on_run: bool = False) -> types.ModuleType:
    module = types.ModuleType("e2b")
    created: dict = {}

    class FakeFiles:
        def __init__(self) -> None:
            self.written: dict[str, str] = {}

        def write(self, path: str, content: str) -> None:
            self.written[path] = content

    class FakeCommands:
        def __init__(self, files: FakeFiles) -> None:
            self._files = files
            self.ran: list[tuple[str, dict]] = []

        def run(self, command: str, **kwargs: object) -> _FakeCommandResult:
            self.ran.append((command, kwargs))
            if timeout_on_run:
                raise _FakeTimeoutException("timed out")
            return _FakeCommandResult(0, "build ok")

    class FakeSandbox:
        def __init__(self) -> None:
            self.files = FakeFiles()
            self.commands = FakeCommands(self.files)
            self.killed = False

        @classmethod
        def create(cls, **kwargs: object) -> FakeSandbox:
            created.update(kwargs)
            created["instance"] = cls()
            return created["instance"]

        def kill(self) -> None:
            self.killed = True

    module.Sandbox = FakeSandbox  # type: ignore[attr-defined]
    module.created = created  # type: ignore[attr-defined]
    return module


def test_e2b_provider_runs_build_in_microvm(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake_e2b_module()
    monkeypatch.setitem(sys.modules, "e2b", fake)
    provider = E2BProvider("e2b_test_key")
    ok, _ = provider.available()
    assert ok
    outcome = build_runner.run_build(
        {"app.py": "x = 1\n"},
        build_timeout_seconds=30,
        install_timeout_seconds=30,
        provider=provider,
    )
    assert outcome.status == "passed", outcome.log_tail
    assert outcome.sandbox == "e2b"
    instance = fake.created["instance"]  # type: ignore[attr-defined]
    assert instance.files.written["/work/app.py"] == "x = 1\n"
    assert instance.killed is True  # disposable VM is torn down
    # No platform secret is ever handed to the VM.
    assert "SECRET_KEY" not in str(fake.created)  # type: ignore[attr-defined]


def test_e2b_provider_timeout_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake_e2b_module(timeout_on_run=True)
    monkeypatch.setitem(sys.modules, "e2b", fake)
    outcome = build_runner.run_build(
        {"app.py": "x = 1\n"},
        build_timeout_seconds=5,
        install_timeout_seconds=5,
        provider=E2BProvider("e2b_test_key"),
    )
    assert outcome.status == "failed"
    assert "timed out" in outcome.log_tail


# ---------------------------------------------------------------------------
# Remote build-service provider (fake transport)
# ---------------------------------------------------------------------------


def test_remote_provider_delegates_build(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {
                "status": "passed",
                "stack": "python",
                "log_tail": "$ compileall",
                "commands": ["compileall"],
                "sandbox": "local",
                "isolation": "service-side local sandbox",
            }

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            assert url.endswith("/v1/build")
            assert kwargs["headers"]["Authorization"] == "Bearer tok"  # type: ignore[index]
            return FakeResponse()

    monkeypatch.setattr(httpx, "Client", FakeClient)
    provider = RemoteBuildServiceProvider("https://builds.example.internal", "tok")
    outcome = build_runner.run_build({"app.py": "x = 1\n"}, provider=provider)
    assert outcome.status == "passed"
    assert outcome.sandbox == "service"
    assert outcome.isolation == "service-side local sandbox"


def test_remote_provider_http_error_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    class FakeResponse:
        status_code = 503

        def json(self) -> dict:
            return {}

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr(httpx, "Client", FakeClient)
    provider = RemoteBuildServiceProvider("https://builds.example.internal", "tok")
    outcome = build_runner.run_build({"app.py": "x = 1\n"}, provider=provider)
    assert outcome.status == "sandbox_unavailable"


# ---------------------------------------------------------------------------
# Build service HTTP surface
# ---------------------------------------------------------------------------


def test_build_service_requires_token_and_builds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.build_service.main import create_app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("BUILD_SERVICE_TOKEN", "svc-token")
    client = TestClient(create_app())
    assert client.get("/health").json() == {"status": "ok"}
    payload = {"files": {"app.py": "x = 1\n"}}
    assert client.post("/v1/build", json=payload).status_code == 401
    assert (
        client.post(
            "/v1/build", json=payload, headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 401
    )
    response = client.post("/v1/build", json=payload, headers={"Authorization": "Bearer svc-token"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "passed"
    assert body["sandbox"] == "local"


def test_build_service_unconfigured_token_is_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.build_service.main import create_app
    from fastapi.testclient import TestClient

    monkeypatch.delenv("BUILD_SERVICE_TOKEN", raising=False)
    client = TestClient(create_app())
    response = client.post("/v1/build", json={"files": {"app.py": "x = 1\n"}})
    assert response.status_code == 503


# ---------------------------------------------------------------------------
# Settings / provider selection + workspace safety
# ---------------------------------------------------------------------------


def test_provider_from_settings() -> None:
    local = sandbox.provider_from_settings(Settings())
    assert isinstance(local, LocalSandboxProvider)

    e2b = sandbox.provider_from_settings(Settings(agent_build_sandbox="e2b"))
    assert isinstance(e2b, E2BProvider)
    assert e2b.available()[0] is False  # no key configured

    service = sandbox.provider_from_settings(Settings(agent_build_sandbox="service"))
    assert isinstance(service, RemoteBuildServiceProvider)
    assert service.available()[0] is False  # no URL/token configured

    with pytest.raises(ValueError):
        Settings(agent_build_sandbox="bogus")


def test_write_workspace_blocks_traversal(tmp_path: Path) -> None:
    sandbox.write_workspace(
        {"../evil.txt": "x", "sub/../../evil2.txt": "y", "ok.txt": "z"}, tmp_path
    )
    assert (tmp_path / "ok.txt").read_text(encoding="utf-8") == "z"
    assert not (tmp_path.parent / "evil.txt").exists()
    assert not (tmp_path.parent / "evil2.txt").exists()
