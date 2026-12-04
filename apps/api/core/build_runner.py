"""Agent build step: apply patches to an isolated copy and build it.

After the agent proposes patches, this module materialises the
*patched* file set (reconstructed from the repo's index snapshot —
never the customer's live repository) into a fresh temporary
directory, detects the stack, and runs the project's own install /
build / test commands.

Sandboxing — stated honestly (see docs/agent.md):

- **Isolation**: builds run in a one-off temp directory that is
  deleted afterwards, as the API's own OS user. This is *not* a
  hardened multi-tenant sandbox (no VM/container boundary): the
  commands are the project's own build scripts, which is exactly the
  code the customer asked the agent to work on. Deployments that need
  stronger isolation should run the API in a container and treat the
  build step as untrusted-code execution inside it.
- **Credentials**: the child environment is a whitelist (PATH, HOME,
  CI, locale) — no AetherMind secrets, no customer GitHub token, no
  API keys are ever passed to build commands. Nothing in the build
  can push to the customer's GitHub: there is no credential to do it
  with, and the workspace copy has no ``.git``.
- **Network**: not blocked at the OS level in this implementation.
  Install steps are expected to talk to public package registries
  (npm / PyPI / crates.io / the Go module proxy) — that is the only
  network access a normal build needs, and it is stated here rather
  than pretended away.
- **Limits**: every command has a hard timeout (install and build
  timeouts are settings), the process group is killed on timeout,
  captured output is truncated to a tail, and the workspace is the
  index snapshot (repos are already size-capped at ingest).

Build *detection*: package.json → Node (``npm install``/``ci``, then
``npm run build`` and ``npm test`` when those scripts exist);
pyproject.toml / requirements.txt → Python (throwaway venv, install,
then ``pytest`` when tests exist, else a ``compileall`` syntax pass);
go.mod → Go (``go build ./...``, ``go test ./...`` when tests exist);
Cargo.toml → Rust (``cargo build``, ``cargo test`` when tests
exist). Anything else is ``not_detected`` — reported, never faked.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

_LOG_TAIL_CHARS = 6_000


@dataclass
class BuildOutcome:
    status: str  # passed | failed | not_detected | not_run
    stack: str | None = None
    log_tail: str = ""
    commands: list[str] = field(default_factory=list)


def detect_stack(files: dict[str, str]) -> str | None:
    names = {path.rsplit("/", 1)[-1] for path in files}
    if "package.json" in names:
        return "node"
    if "pyproject.toml" in names or "requirements.txt" in names or "setup.py" in names:
        return "python"
    if "go.mod" in names:
        return "go"
    if "Cargo.toml" in names:
        return "rust"
    # Manifest-free Python repos are common (scripts, small services):
    # the venv + pytest/compileall path works without one, so a tree of
    # .py files still counts as a detectable Python stack.
    if any(path.endswith(".py") for path in files):
        return "python"
    return None


def _clean_env(home: Path) -> dict[str, str]:
    """Whitelisted child environment — no service secrets, no tokens."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "CI": "1",
        "LANG": "C.UTF-8",
        "npm_config_audit": "false",
        "npm_config_fund": "false",
        "PIP_NO_INPUT": "1",
    }
    return env


def _run(
    command: list[str], *, cwd: Path, env: dict[str, str], timeout: int
) -> tuple[int | None, str]:
    """Run one command in its own process group; kill the group on timeout.

    Returns (exit_code, combined_output); exit_code is None on timeout.
    """
    try:
        proc = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        return 127, f"could not start {command[0]}: {exc}"
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out or ""
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        return None, (out or "") + f"\n[command timed out after {timeout}s and was killed]"


def _tail(text: str) -> str:
    return text[-_LOG_TAIL_CHARS:] if len(text) > _LOG_TAIL_CHARS else text


def _write_workspace(files: dict[str, str], dest: Path) -> None:
    for rel, content in files.items():
        path = (dest / rel).resolve()
        if not str(path).startswith(str(dest.resolve())):
            continue  # path traversal in a path name — skip, never write outside
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _node_commands(files: dict[str, str], root: Path) -> list[tuple[str, list[str], bool]]:
    """(label, argv, is_install) for a Node project."""
    commands: list[tuple[str, list[str], bool]] = []
    if any(p.rsplit("/", 1)[-1] == "package-lock.json" for p in files):
        commands.append(("npm ci", ["npm", "ci", "--no-audit", "--no-fund"], True))
    else:
        commands.append(("npm install", ["npm", "install", "--no-audit", "--no-fund"], True))
    scripts: dict[str, str] = {}
    pkg = files.get("package.json")
    if pkg:
        try:
            scripts = json.loads(pkg).get("scripts", {}) or {}
        except ValueError:
            scripts = {}
    if "build" in scripts:
        commands.append(("npm run build", ["npm", "run", "build"], False))
    if "test" in scripts:
        commands.append(("npm test", ["npm", "test", "--silent"], False))
    return commands


def _python_commands(files: dict[str, str], root: Path) -> list[tuple[str, list[str], bool]]:
    venv = root / ".venv-build"
    python = str(venv / "bin" / "python")
    commands: list[tuple[str, list[str], bool]] = [
        ("python -m venv", ["python3", "-m", "venv", str(venv)], True),
    ]
    if "requirements.txt" in files:
        commands.append(
            (
                "pip install -r requirements.txt",
                [python, "-m", "pip", "install", "-q", "-r", "requirements.txt"],
                True,
            )
        )
    elif "pyproject.toml" in files:
        commands.append(("pip install .", [python, "-m", "pip", "install", "-q", "."], True))
    has_tests = any(
        p.rsplit("/", 1)[-1].startswith("test_") and p.endswith(".py") for p in files
    ) or any("/tests/" in f"/{p}" for p in files)
    if has_tests:
        commands.append(
            ("pip install pytest", [python, "-m", "pip", "install", "-q", "pytest"], True)
        )
        commands.append(("pytest", [python, "-m", "pytest", "-q", "-x"], False))
    else:
        commands.append(("compileall", [python, "-m", "compileall", "-q", "."], False))
    return commands


def _go_commands(files: dict[str, str], root: Path) -> list[tuple[str, list[str], bool]]:
    commands = [("go build", ["go", "build", "./..."], False)]
    if any(p.endswith("_test.go") for p in files):
        commands.append(("go test", ["go", "test", "./..."], False))
    return commands


def _rust_commands(files: dict[str, str], root: Path) -> list[tuple[str, list[str], bool]]:
    commands = [("cargo build", ["cargo", "build"], False)]
    if any("/tests/" in f"/{p}" or p.rsplit("/", 1)[-1] == "lib.rs" for p in files):
        commands.append(("cargo test", ["cargo", "test", "--quiet"], False))
    return commands


_STACK_COMMANDS = {
    "node": _node_commands,
    "python": _python_commands,
    "go": _go_commands,
    "rust": _rust_commands,
}

_STACK_TOOLS = {"node": "npm", "python": "python3", "go": "go", "rust": "cargo"}


def run_build(
    files: dict[str, str],
    *,
    build_timeout_seconds: int = 120,
    install_timeout_seconds: int = 180,
) -> BuildOutcome:
    """Materialise ``files`` in a temp dir and run the detected build.

    Never raises: every failure mode is reported in the outcome.
    """
    stack = detect_stack(files)
    if stack is None:
        return BuildOutcome(
            status="not_detected",
            stack=None,
            log_tail="No recognised build system (package.json, Python, go.mod, Cargo.toml).",
        )
    tool = _STACK_TOOLS[stack]
    if shutil.which(tool) is None:
        return BuildOutcome(
            status="not_run",
            stack=stack,
            log_tail=f"{tool} is not available on this host, so the build could not be run.",
        )
    workdir = Path(tempfile.mkdtemp(prefix="aethermind-build-"))
    try:
        _write_workspace(files, workdir)
        env = _clean_env(workdir)
        labels: list[str] = []
        combined: list[str] = []
        for label, argv, is_install in _STACK_COMMANDS[stack](files, workdir):
            timeout = install_timeout_seconds if is_install else build_timeout_seconds
            code, out = _run(argv, cwd=workdir, env=env, timeout=timeout)
            labels.append(label)
            combined.append(f"$ {label}\n{out.strip()}")
            if code is None or code != 0:
                status = "failed"
                log.info("agent_build_failed", stack=stack, command=label, exit_code=code)
                return BuildOutcome(
                    status=status,
                    stack=stack,
                    log_tail=_tail("\n\n".join(combined)),
                    commands=labels,
                )
        log.info("agent_build_passed", stack=stack, commands=labels)
        return BuildOutcome(
            status="passed", stack=stack, log_tail=_tail("\n\n".join(combined)), commands=labels
        )
    except Exception as exc:  # the build step must never crash the agent run
        log.warning("agent_build_error", error=repr(exc))
        return BuildOutcome(status="not_run", stack=stack, log_tail=f"Build step error: {exc}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


__all__ = ["BuildOutcome", "detect_stack", "run_build"]
