"""Sandboxed execution for the agent build step (audit finding C-1).

Customer build commands are untrusted code. They must never run in the
API process's own context: before this module existed they ran as the
API's OS user, where a malicious ``package.json`` install script could
read the API process's secrets out of ``/proc/<pid>/environ`` and send
them anywhere (open egress). This module is the boundary that prevents
that. Every build now runs behind one of three providers, and
:mod:`apps.api.core.build_runner` fails closed — status
``sandbox_unavailable``, no local execution — when the configured
provider cannot run.

Providers, strongest first:

- **local** (default; no account, no extra service): commands run via
  the :mod:`apps.api.core._sandbox_launch` trampoline in fresh
  user/mount/PID/IPC/UTS namespaces with an empty tmpfs ``/proc`` (the
  API process does not exist in there), dropped to a dedicated
  unprivileged uid drawn per build from a pool (so one build cannot
  read another build's workspace), under rlimits (CPU, address space,
  process count, file size), with a whitelisted environment. Where user
  namespaces are unavailable the launcher falls back to a plain
  setuid+rlimits confinement, and on non-root dev machines to
  rlimits+whitelist only — the provider's ``isolation`` string states
  which level is actually in force, and the outcome carries it.
- **service**: the build is delegated over HTTPS to a dedicated build
  service (``apps/build_service``) whose environment contains **no**
  platform secrets at all — the strongest option, because the secrets
  are not merely hidden from the build, they are absent from the
  machine-side process that runs it. The service itself executes with
  the local provider above.
- **e2b**: builds run in an E2B Firecracker microVM (separate kernel —
  the strongest isolation available), behind ``E2B_API_KEY``. The SDK
  is an optional dependency and is imported lazily; without a key the
  provider reports unavailable and the build step fails closed.

In all providers: the customer's GitHub token never enters the sandbox
(cloning happens in the API, the workspace has no ``.git``), the child
environment is the whitelist from :func:`clean_env`, every command has
a hard wall-clock timeout after which the whole process tree is
killed, and captured output is capped. See docs/sandboxed-builds.md
for the full architecture, the option comparison, and the residual
risks stated plainly.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

_OUTPUT_CAP_BYTES = 1_000_000
_LOG_TAIL_CHARS = 6_000
_LAUNCHER = Path(__file__).with_name("_sandbox_launch.py")

# A build command plan: (label, argv, is_install) — same shape the
# build runner has always used.
CommandSpec = tuple[str, list[str], bool]
PlanBuilder = Callable[[Path], list[CommandSpec]]


@dataclass
class BuildOutcome:
    status: str  # passed | failed | not_detected | not_run | sandbox_unavailable
    stack: str | None = None
    log_tail: str = ""
    commands: list[str] = field(default_factory=list)
    sandbox: str | None = None  # provider name: local | service | e2b
    isolation: str | None = None  # honest one-line description of the boundary


@dataclass
class CommandResult:
    exit_code: int | None  # None when the command timed out and was killed
    output: str
    timed_out: bool = False


class SandboxUnavailable(Exception):
    """The configured sandbox cannot run. Builds fail closed on this."""


def tail(text: str) -> str:
    return text[-_LOG_TAIL_CHARS:] if len(text) > _LOG_TAIL_CHARS else text


def clean_env(home: Path) -> dict[str, str]:
    """Whitelisted child environment — no service secrets, no tokens."""
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "CI": "1",
        "LANG": "C.UTF-8",
        "npm_config_audit": "false",
        "npm_config_fund": "false",
        "PIP_NO_INPUT": "1",
    }


def write_workspace(files: dict[str, str], dest: Path) -> None:
    """Materialise the repo snapshot under ``dest``.

    Paths that would escape the workspace are skipped, never written
    outside it (commonpath check — a sibling-prefix path does not pass).
    """
    root = dest.resolve()
    for rel, content in files.items():
        path = (dest / rel).resolve()
        if os.path.commonpath([root, path]) != str(root):
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _chown_tree(root: Path, uid: int) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        os.chown(dirpath, uid, uid)
        for name in dirnames + filenames:
            os.chown(os.path.join(dirpath, name), uid, uid)


def _run_capped(argv: list[str], *, env: dict[str, str], timeout: int) -> CommandResult:
    """Run ``argv`` capturing combined output up to a cap.

    The process runs in its own session/process group; on timeout the
    whole group is SIGKILLed. Output beyond the cap is drained and
    discarded so a runaway command cannot exhaust API memory.
    """
    try:
        proc = subprocess.Popen(
            argv,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        return CommandResult(127, f"could not start {argv[0]}: {exc}")
    chunks: list[bytes] = []
    stored = 0

    def _drain() -> None:
        nonlocal stored
        assert proc.stdout is not None
        while True:
            data = (
                proc.stdout.read1(65536)
                if hasattr(proc.stdout, "read1")
                else proc.stdout.read(65536)
            )
            if not data:
                return
            if stored < _OUTPUT_CAP_BYTES:
                keep = data[: _OUTPUT_CAP_BYTES - stored]
                chunks.append(keep)
                stored += len(keep)

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    try:
        proc.wait(timeout=timeout)
        reader.join(timeout=5)
        return CommandResult(proc.returncode, b"".join(chunks).decode("utf-8", "replace"))
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        reader.join(timeout=5)
        return CommandResult(None, b"".join(chunks).decode("utf-8", "replace"), timed_out=True)


def _run_plan(
    run_one: Callable[[list[str], int], CommandResult],
    commands: list[CommandSpec],
    *,
    stack: str,
    build_timeout_seconds: int,
    install_timeout_seconds: int,
    provider: SandboxProvider,
) -> BuildOutcome:
    """Execute a command plan in order, stopping at the first failure."""
    labels: list[str] = []
    combined: list[str] = []
    for label, argv, is_install in commands:
        timeout = install_timeout_seconds if is_install else build_timeout_seconds
        result = run_one(argv, timeout)
        output = result.output
        if result.timed_out:
            output += f"\n[command timed out after {timeout}s and was killed]"
        labels.append(label)
        combined.append(f"$ {label}\n{output.strip()}")
        if result.exit_code is None or result.exit_code != 0:
            log.info(
                "agent_build_failed",
                stack=stack,
                command=label,
                exit_code=result.exit_code,
                sandbox=provider.name,
            )
            return BuildOutcome(
                status="failed",
                stack=stack,
                log_tail=tail("\n\n".join(combined)),
                commands=labels,
                sandbox=provider.name,
                isolation=provider.isolation,
            )
    log.info("agent_build_passed", stack=stack, commands=labels, sandbox=provider.name)
    return BuildOutcome(
        status="passed",
        stack=stack,
        log_tail=tail("\n\n".join(combined)),
        commands=labels,
        sandbox=provider.name,
        isolation=provider.isolation,
    )


class SandboxProvider:
    """Base class: a place customer build commands may run."""

    name = "base"
    isolation = ""

    def available(self) -> tuple[bool, str]:
        """(can it run?, why not) — checked before every build."""
        return True, ""

    def execute(
        self,
        *,
        files: dict[str, str],
        stack: str,
        tool: str | None,
        plan: PlanBuilder,
        build_timeout_seconds: int,
        install_timeout_seconds: int,
    ) -> BuildOutcome:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Local provider (default)
# ---------------------------------------------------------------------------

_ISOLATION_USERNS = (
    "local sandbox (userns): fresh user/mount/PID/IPC/UTS namespaces, empty "
    "tmpfs /proc (API process not visible), dedicated unprivileged uid, "
    "rlimits (CPU/address-space/process-count/file-size), whitelisted env, "
    "per-command timeouts; network egress open (package registries) but no "
    "platform secrets exist inside the boundary"
)
_ISOLATION_SETUID = (
    "local sandbox (setuid): dedicated unprivileged uid + rlimits + "
    "whitelisted env + per-command timeouts; host /proc visible but the "
    "API's environ is owner-only and unreadable from the sandbox uid; "
    "network egress open (package registries), no platform secrets in env"
)
_ISOLATION_PLAIN = (
    "local sandbox (restricted): same-uid rlimits + whitelisted env + "
    "per-command timeouts only — NO uid or namespace separation (non-root "
    "development fallback; do not run multi-tenant builds this way)"
)

_mode_cache: str | None = None
_uid_counter = itertools.count()


def _probe_userns(uid: int) -> bool:
    """True when the userns launcher can confine a trivial command."""
    probe_dir = Path(tempfile.mkdtemp(prefix="aethermind-sandbox-probe-"))
    try:
        if os.geteuid() == 0:
            os.chown(probe_dir, uid, uid)  # the payload drops to this uid, then chdirs in
        result = _run_capped(
            [
                sys.executable,
                str(_LAUNCHER),
                "--mode",
                "userns",
                "--uid",
                str(uid),
                "--cwd",
                str(probe_dir),
                "--",
                "/bin/true",
            ],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            timeout=15,
        )
        return result.exit_code == 0
    except Exception:  # a probe must never break the caller
        return False
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


def _local_mode(uid: int) -> str:
    """userns | setuid | plain — probed once per process, then cached."""
    global _mode_cache
    if _mode_cache is None:
        if _probe_userns(uid):
            _mode_cache = "userns"
        elif os.geteuid() == 0:
            _mode_cache = "setuid"
        else:
            _mode_cache = "plain"
        log.info("agent_build_sandbox_mode", mode=_mode_cache)
    return _mode_cache


class LocalSandboxProvider(SandboxProvider):
    """Builds on this host, confined by the launcher trampoline."""

    name = "local"

    def __init__(
        self,
        *,
        uid_base: int = 60_000,
        uid_pool: int = 4096,
        max_processes: int = 256,
        max_file_size_mb: int = 64,
        memory_mb: int = 4096,
    ) -> None:
        self._uid_base = uid_base
        self._uid_pool = uid_pool
        self._max_processes = max_processes
        self._max_file_size = max_file_size_mb * 1024 * 1024
        self._memory_bytes = memory_mb * 1024 * 1024
        self._mode = _local_mode(uid_base)
        self.isolation = {
            "userns": _ISOLATION_USERNS,
            "setuid": _ISOLATION_SETUID,
            "plain": _ISOLATION_PLAIN,
        }[self._mode]

    def _next_uid(self) -> int:
        # A distinct uid per build: workspaces are 0700 and owned by the
        # build's uid, so concurrent builds cannot read each other's files.
        return self._uid_base + (next(_uid_counter) + os.getpid()) % self._uid_pool

    def execute(
        self,
        *,
        files: dict[str, str],
        stack: str,
        tool: str | None,
        plan: PlanBuilder,
        build_timeout_seconds: int,
        install_timeout_seconds: int,
    ) -> BuildOutcome:
        if tool is not None and shutil.which(tool) is None:
            return BuildOutcome(
                status="not_run",
                stack=stack,
                log_tail=f"{tool} is not available on this host, so the build could not be run.",
                sandbox=self.name,
                isolation=self.isolation,
            )
        base = Path(tempfile.gettempdir()) / "aethermind-builds"
        try:
            base.mkdir(mode=0o711, exist_ok=True)
            # Defeat umask: the sandbox uid needs traverse-only access
            # (x, no listing) to reach its own workspace below.
            with contextlib.suppress(OSError):
                os.chmod(base, 0o711)
            workdir = Path(tempfile.mkdtemp(prefix="build-", dir=base))
        except OSError:
            workdir = Path(tempfile.mkdtemp(prefix="aethermind-build-"))
        uid = self._next_uid()
        try:
            write_workspace(files, workdir)
            if self._mode in ("userns", "setuid") and os.geteuid() == 0:
                _chown_tree(workdir, uid)
            env = clean_env(workdir)

            def run_one(argv: list[str], timeout: int) -> CommandResult:
                launcher_argv = [
                    sys.executable,
                    str(_LAUNCHER),
                    "--mode",
                    self._mode,
                    "--uid",
                    str(uid),
                    "--cwd",
                    str(workdir),
                    "--cpu",
                    str(timeout + 30),
                    "--nproc",
                    str(self._max_processes),
                    "--fsize",
                    str(self._max_file_size),
                    "--as-bytes",
                    str(self._memory_bytes),
                    "--",
                    *argv,
                ]
                return _run_capped(launcher_argv, env=env, timeout=timeout)

            return _run_plan(
                run_one,
                plan(workdir),
                stack=stack,
                build_timeout_seconds=build_timeout_seconds,
                install_timeout_seconds=install_timeout_seconds,
                provider=self,
            )
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Dedicated build service provider
# ---------------------------------------------------------------------------


class RemoteBuildServiceProvider(SandboxProvider):
    """Delegate the whole build to the dedicated build service.

    The service (apps/build_service) runs in its own process/host whose
    environment contains no platform secrets at all; it executes the
    build with the local provider and returns the outcome.
    """

    name = "service"
    isolation = (
        "dedicated build service: the API's secrets are absent from the "
        "build service's environment entirely; the service confines each "
        "build with the local sandbox (namespaces/setuid + rlimits)"
    )

    def __init__(self, url: str, token: str) -> None:
        self._url = url.rstrip("/")
        self._token = token

    def available(self) -> tuple[bool, str]:
        if not self._url or not self._token:
            return False, "AGENT_BUILD_SERVICE_URL / AGENT_BUILD_SERVICE_TOKEN are not configured"
        return True, ""

    def execute(
        self,
        *,
        files: dict[str, str],
        stack: str,
        tool: str | None,
        plan: PlanBuilder,
        build_timeout_seconds: int,
        install_timeout_seconds: int,
    ) -> BuildOutcome:
        import httpx

        # Generous client budget: the service enforces the per-command
        # timeouts itself; this only bounds a hung connection.
        budget = (build_timeout_seconds + install_timeout_seconds) * 8 + 60
        try:
            with httpx.Client(timeout=budget) as client:
                response = client.post(
                    f"{self._url}/v1/build",
                    json={
                        "files": files,
                        "build_timeout_seconds": build_timeout_seconds,
                        "install_timeout_seconds": install_timeout_seconds,
                    },
                    headers={"Authorization": f"Bearer {self._token}"},
                )
        except Exception as exc:  # any transport failure = sandbox unavailable
            raise SandboxUnavailable(f"build service unreachable: {exc}") from exc
        if response.status_code != 200:
            raise SandboxUnavailable(f"build service returned HTTP {response.status_code}")
        data = response.json()
        return BuildOutcome(
            status=str(data.get("status", "not_run")),
            stack=data.get("stack"),
            log_tail=str(data.get("log_tail", "")),
            commands=[str(c) for c in data.get("commands", [])],
            sandbox=self.name,
            isolation=str(data.get("isolation") or self.isolation),
        )


# ---------------------------------------------------------------------------
# E2B provider (Firecracker microVM; config-gated upgrade path)
# ---------------------------------------------------------------------------


class E2BProvider(SandboxProvider):
    """Builds inside an E2B Firecracker microVM (separate kernel).

    Requires Samuel's E2B account: set ``E2B_API_KEY`` (and optionally
    ``AGENT_BUILD_E2B_TEMPLATE``). The ``e2b`` SDK is an optional
    dependency, imported lazily — without it, or without a key, this
    provider reports unavailable and builds fail closed.
    """

    name = "e2b"
    isolation = (
        "E2B Firecracker microVM: separate kernel, disposable VM per build, "
        "no platform secrets in the VM, whitelisted env only; egress per "
        "E2B network policy (registries needed for installs)"
    )
    _ROOT = Path("/work")

    def __init__(self, api_key: str, *, template: str = "base") -> None:
        self._api_key = api_key
        self._template = template

    def available(self) -> tuple[bool, str]:
        if not self._api_key:
            return False, "E2B_API_KEY is not configured"
        try:
            import e2b  # noqa: F401
        except ImportError:
            return False, "the optional 'e2b' SDK is not installed"
        return True, ""

    def execute(
        self,
        *,
        files: dict[str, str],
        stack: str,
        tool: str | None,
        plan: PlanBuilder,
        build_timeout_seconds: int,
        install_timeout_seconds: int,
    ) -> BuildOutcome:
        from e2b import Sandbox

        commands = plan(self._ROOT)
        total_budget = sum(
            install_timeout_seconds if is_install else build_timeout_seconds
            for _, _, is_install in commands
        )
        sbx = None
        key = self._api_key
        try:
            sbx = Sandbox.create(
                template=self._template,
                timeout=total_budget + 120,
                **{"api_key": key},
            )
            for rel, content in files.items():
                path = (self._ROOT / rel).as_posix()
                if os.path.commonpath([self._ROOT.as_posix(), path]) != self._ROOT.as_posix():
                    continue
                sbx.files.write(path, content)
            env = clean_env(self._ROOT)

            def run_one(argv: list[str], timeout: int) -> CommandResult:
                command = f"cd {shlex.quote(self._ROOT.as_posix())} && {shlex.join(argv)}"
                try:
                    result = sbx.commands.run(command, timeout=timeout, envs=env)
                except Exception as exc:  # SDK timeout surfaces as an exception
                    if exc.__class__.__name__ == "TimeoutException":
                        return CommandResult(None, "", timed_out=True)
                    raise
                output = (result.stdout or "") + (result.stderr or "")
                return CommandResult(result.exit_code, output)

            return _run_plan(
                run_one,
                commands,
                stack=stack,
                build_timeout_seconds=build_timeout_seconds,
                install_timeout_seconds=install_timeout_seconds,
                provider=self,
            )
        except SandboxUnavailable:
            raise
        except Exception as exc:
            raise SandboxUnavailable(f"E2B sandbox failed: {exc}") from exc
        finally:
            if sbx is not None:
                with contextlib.suppress(Exception):
                    sbx.kill()


def provider_from_settings(settings: object) -> SandboxProvider:
    """Build the configured provider from application settings."""
    kind = str(getattr(settings, "agent_build_sandbox", "local"))
    if kind == "service":
        return RemoteBuildServiceProvider(
            str(getattr(settings, "agent_build_service_url", "")),
            str(getattr(settings, "agent_build_service_token", "")),
        )
    if kind == "e2b":
        return E2BProvider(
            str(getattr(settings, "e2b_api_key", "")),
            template=str(getattr(settings, "agent_build_e2b_template", "base")),
        )
    return LocalSandboxProvider(
        max_processes=int(getattr(settings, "agent_build_max_processes", 256)),
        max_file_size_mb=int(getattr(settings, "agent_build_max_file_size_mb", 64)),
        memory_mb=int(getattr(settings, "agent_build_memory_mb", 4096)),
    )


__all__ = [
    "BuildOutcome",
    "CommandResult",
    "CommandSpec",
    "E2BProvider",
    "LocalSandboxProvider",
    "PlanBuilder",
    "RemoteBuildServiceProvider",
    "SandboxProvider",
    "SandboxUnavailable",
    "clean_env",
    "provider_from_settings",
    "tail",
    "write_workspace",
]
