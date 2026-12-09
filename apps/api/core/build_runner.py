"""Agent build step: apply patches to an isolated copy and build it.

After the agent proposes patches, this module materialises the
*patched* file set (reconstructed from the repo's index snapshot —
never the customer's live repository), detects the stack, plans the
project's own install / build / test commands, and hands execution to
a **sandbox provider** (:mod:`apps.api.core.sandbox`).

Sandboxing — the short version (full story: docs/sandboxed-builds.md):

- **Nothing executes in the API process's context, ever.** Audit
  finding C-1: builds used to run as the API's own OS user, where
  customer code could read the platform's secrets from
  ``/proc/<api-pid>/environ`` and exfiltrate them over open egress.
  Execution now happens only inside the configured sandbox boundary
  (local namespaces + dedicated uid by default; a dedicated build
  service or an E2B microVM when configured). If the sandbox is
  unavailable or misconfigured, the build reports
  ``sandbox_unavailable`` and **no code runs** — fail closed, never a
  fallback to local execution.
- **Credentials**: the child environment is a whitelist (PATH, HOME,
  CI, locale) — no AetherMind secrets, no customer GitHub token, no
  API keys are ever passed to build commands. Nothing in the build
  can push to the customer's GitHub: there is no credential to do it
  with, and the workspace copy has no ``.git``.
- **Limits**: per-command hard timeouts (process tree killed on
  expiry), rlimits (CPU / address space / process count / file size),
  capped captured output, and the workspace is the index snapshot
  (repos are already size-capped at ingest).

Build *detection*: package.json → Node (``npm ci/install``, then
``npm run build`` and ``npm test`` when those scripts exist);
pyproject.toml / requirements.txt → Python (throwaway venv, install,
then ``pytest`` when tests exist, else a ``compileall`` syntax pass);
go.mod → Go (``go build ./...``, ``go test ./...`` when tests exist);
Cargo.toml → Rust (``cargo build``, ``cargo test`` when tests
exist). Anything else is ``not_detected`` — reported, never faked.
"""

from __future__ import annotations

import json
from pathlib import Path

import structlog

from apps.api.core.sandbox import (
    BuildOutcome,
    LocalSandboxProvider,
    SandboxProvider,
    SandboxUnavailable,
)

log = structlog.get_logger(__name__)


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
    provider: SandboxProvider | None = None,
) -> BuildOutcome:
    """Build ``files`` inside the configured sandbox. Never raises.

    Every failure mode is reported in the outcome. When the sandbox
    cannot run, the status is ``sandbox_unavailable`` and **no customer
    code is executed anywhere** (fail closed — audit finding C-1).
    """
    stack = detect_stack(files)
    if stack is None:
        return BuildOutcome(
            status="not_detected",
            stack=None,
            log_tail="No recognised build system (package.json, Python, go.mod, Cargo.toml).",
        )
    if provider is None:
        provider = LocalSandboxProvider()
    ok, reason = provider.available()
    if not ok:
        log.warning("agent_build_sandbox_unavailable", sandbox=provider.name, reason=reason)
        return BuildOutcome(
            status="sandbox_unavailable",
            stack=stack,
            log_tail=(
                f"The build sandbox ({provider.name}) is unavailable: {reason}. "
                "No build commands were executed."
            ),
            sandbox=provider.name,
            isolation=provider.isolation,
        )

    def plan(root: Path) -> list[tuple[str, list[str], bool]]:
        return _STACK_COMMANDS[stack](files, root)

    try:
        return provider.execute(
            files=files,
            stack=stack,
            tool=_STACK_TOOLS[stack],
            plan=plan,
            build_timeout_seconds=build_timeout_seconds,
            install_timeout_seconds=install_timeout_seconds,
        )
    except SandboxUnavailable as exc:
        log.warning("agent_build_sandbox_unavailable", sandbox=provider.name, reason=str(exc))
        return BuildOutcome(
            status="sandbox_unavailable",
            stack=stack,
            log_tail=(
                f"The build sandbox ({provider.name}) could not run: {exc}. "
                "No build commands were executed."
            ),
            sandbox=provider.name,
            isolation=provider.isolation,
        )
    except Exception as exc:  # the build step must never crash the agent run
        log.warning("agent_build_error", error=repr(exc), sandbox=provider.name)
        return BuildOutcome(
            status="not_run",
            stack=stack,
            log_tail=f"Build step error: {exc}",
            sandbox=provider.name,
            isolation=provider.isolation,
        )


def planned_command_names(files: dict[str, str], root: Path) -> list[str]:
    """The command names ``run_build`` would execute for this file map.

    The Engineering Lab's test experiments authorize exactly this set
    through the broker before running: the names are computed from the
    same per-stack builders the sandbox plan uses, against a
    materialised tree (``root``), so what an experiment declares is
    what the sandbox will run — never a paraphrase.
    """
    stack = detect_stack(files)
    if stack is None:
        return []
    return [name for name, _argv, _install in _STACK_COMMANDS[stack](files, root)]


__all__ = ["BuildOutcome", "detect_stack", "planned_command_names", "run_build"]
