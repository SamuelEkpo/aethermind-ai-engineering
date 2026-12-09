"""Engineering Lab execution service (Rev 2.0 Capability 9, T13).

The Lab is a unified experiments surface over engines that already
exist — it invents no new execution machinery:

* ``test`` experiments run the project's own build/test sequence in
  the sandbox through the execution broker (the only path to the
  sandbox). The command set authorized through the broker is computed
  by :func:`apps.api.core.build_runner.planned_command_names` from
  the same per-stack builders the sandbox plan uses, so what the
  experiment declares is what runs. The authorizing act is the
  owner's own authenticated experiment creation — the same pattern
  as architecture scans and visual runs — and the run is recorded
  on the experiment row and in the audit log.
* ``api`` experiments probe an HTTP endpoint server-side, guarded by
  the visual testing SSRF policy (public targets only), recording
  status, timing, headers and a capped, redacted body excerpt.
* ``debug`` experiments are carried by a real Debugging Lab task
  (``kind="debug"``) created through the normal task path; the
  experiment record links to it and mirrors its status on read.

Every experiment record carries its full declared inputs, so any
run can be re-run from its record. Outputs are recorded verbatim —
statuses, commands actually executed, log tails, sandbox isolation
reports — never summarised into claims the evidence doesn't support.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import structlog
from packages.agent_engine import broker as broker_module
from packages.agent_engine import workspace as workspace_module

from apps.api.core import browser_harness
from apps.api.core.build_runner import planned_command_names
from apps.api.core.redaction import redact_text
from apps.api.core.sandbox import SandboxProvider
from apps.api.core.task_store import LabExperimentRecord, TaskStore

log = structlog.get_logger(__name__)

LAB_KINDS = ("test", "debug", "api")

# Lab modules by engine state — the workspace renders this honestly:
# a module is "available" only when a real engine backs it.
LAB_MODULES: tuple[dict[str, Any], ...] = (
    {
        "slug": "test",
        "name": "Test Lab",
        "state": "available",
        "description": "Run a project's build/test sequence in the sandbox and keep the evidence.",
    },
    {
        "slug": "debug",
        "name": "Debug Lab",
        "state": "available",
        "description": "Reproduction-first debugging investigations, carried by a debug task.",
    },
    {
        "slug": "api",
        "name": "API Lab",
        "state": "available",
        "description": "Probe an HTTP endpoint and record the response evidence.",
    },
    {
        "slug": "code",
        "name": "Code Lab",
        "state": "planned",
        "description": "Ad-hoc code experimentation and execution.",
    },
    {
        "slug": "security",
        "name": "Security Lab",
        "state": "planned",
        "description": "Authorized defensive security testing.",
    },
    {
        "slug": "database",
        "name": "Database Lab",
        "state": "planned",
        "description": "Schema and query investigation.",
    },
    {
        "slug": "performance",
        "name": "Performance Lab",
        "state": "planned",
        "description": "Profiling and performance analysis.",
    },
    {
        "slug": "browser",
        "name": "Browser Lab",
        "state": "planned",
        "description": "UI and browser testing sessions (visual testing lives in its own panel today).",
    },
)

_BODY_CAP = 4 * 1024
_API_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
_API_TIMEOUT_SECONDS = 30.0


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


class LabError(Exception):
    """A lab input the route layer maps to a client error."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def create_experiment(
    store: TaskStore,
    *,
    owner_user_id: str,
    project_id: str,
    repository_id: str | None,
    kind: str,
    title: str,
    inputs: dict[str, Any],
    rerun_of_id: str | None = None,
) -> LabExperimentRecord:
    record = store.create_lab_experiment(
        {
            "id": str(uuid.uuid4()),
            "project_id": project_id,
            "owner_user_id": owner_user_id,
            "repository_id": repository_id,
            "kind": kind,
            "title": title,
            "inputs_json": json.dumps(inputs, sort_keys=True),
            "status": "running",
            "outputs_json": None,
            "task_id": None,
            "rerun_of_id": rerun_of_id,
            "created_at": _now_iso(),
            "finished_at": None,
        }
    )
    store.append_event(
        owner_user_id=owner_user_id,
        project_id=project_id,
        session_id=None,
        task_id=None,
        plan_id=None,
        event_type="lab.experiment_created",
        actor="user",
        payload={"experiment_id": record.id, "kind": kind, "title": title},
    )
    return record


def _finish(
    store: TaskStore,
    record: LabExperimentRecord,
    *,
    status: str,
    outputs: dict[str, Any],
) -> LabExperimentRecord:
    store.update_lab_experiment(
        record.owner_user_id,
        record.id,
        {
            "status": status,
            "outputs_json": json.dumps(outputs, sort_keys=True),
            "finished_at": _now_iso(),
        },
    )
    store.append_event(
        owner_user_id=record.owner_user_id,
        project_id=record.project_id,
        session_id=None,
        task_id=record.task_id,
        plan_id=None,
        event_type="lab.experiment_completed" if status == "completed" else "lab.experiment_failed",
        actor="lab",
        payload={"experiment_id": record.id, "kind": record.kind, "status": status},
    )
    updated = store.get_lab_experiment(record.owner_user_id, record.id)
    assert updated is not None
    return updated


def run_test_experiment(
    store: TaskStore,
    *,
    record: LabExperimentRecord,
    repo_root: Path,
    provider: SandboxProvider | None,
) -> LabExperimentRecord:
    """Run the repository's build/test sequence through the broker."""
    try:
        files = workspace_module.read_tree(repo_root)
        commands = planned_command_names(files, repo_root)
        if not commands:
            return _finish(
                store,
                record,
                status="failed",
                outputs={
                    "reason": "no_build_system_detected",
                    "detail": (
                        "No recognised build system (package.json, Python, go.mod, "
                        "Cargo.toml) in this repository — nothing was executed."
                    ),
                    "commands": [],
                },
            )
        outcome = broker_module.run_verification(
            files,
            approved_commands=commands,
            provider=provider,
        )
    except broker_module.BrokerRefusal as exc:
        return _finish(
            store, record, status="error", outputs={"reason": "broker_refusal", "detail": str(exc)}
        )
    except Exception as exc:  # noqa: BLE001 - the record must carry the failure
        log.warning("lab_test_experiment_error", experiment_id=record.id, error=repr(exc))
        return _finish(
            store, record, status="error", outputs={"reason": "execution_error", "detail": str(exc)}
        )
    status = "completed" if outcome.status == "passed" else "failed"
    return _finish(
        store,
        record,
        status=status,
        outputs={
            "build_status": outcome.status,
            "stack": outcome.stack,
            "commands": list(outcome.commands),
            "log_tail": outcome.log_tail,
            "sandbox": outcome.sandbox,
            "isolation": outcome.isolation,
        },
    )


def run_api_experiment(
    store: TaskStore,
    *,
    record: LabExperimentRecord,
    client: httpx.Client | None = None,
) -> LabExperimentRecord:
    """Probe the declared HTTP endpoint under the SSRF guard."""
    inputs = record.input_data()
    method = str(inputs.get("method") or "GET").upper()
    url = str(inputs.get("url") or "")
    if method not in _API_METHODS:
        raise LabError("lab_method_invalid", f"method must be one of: {', '.join(_API_METHODS)}.")
    try:
        browser_harness.validate_target_url(url)
        browser_harness.validate_redirect_chain(url)
    except browser_harness.VisualTargetError as exc:
        raise LabError("lab_target_blocked", str(exc)) from exc
    headers = inputs.get("headers")
    if not isinstance(headers, dict):
        headers = {}
    body = inputs.get("body")
    own_client = client is None
    client = client or httpx.Client(timeout=_API_TIMEOUT_SECONDS, follow_redirects=False)
    started = time.perf_counter()
    try:
        response = client.request(
            method,
            url,
            headers={str(k): str(v) for k, v in headers.items()},
            content=body.encode("utf-8") if isinstance(body, str) and body else None,
        )
    except httpx.HTTPError as exc:
        return _finish(
            store,
            record,
            status="error",
            outputs={
                "reason": "request_failed",
                "detail": redact_text(str(exc))[:500],
                "method": method,
                "url": url,
                "elapsed_ms": round((time.perf_counter() - started) * 1000),
            },
        )
    finally:
        if own_client:
            client.close()
    elapsed_ms = round((time.perf_counter() - started) * 1000)
    excerpt = redact_text(response.text or "")[:_BODY_CAP]
    return _finish(
        store,
        record,
        status="completed",
        outputs={
            "method": method,
            "url": url,
            "status_code": response.status_code,
            "elapsed_ms": elapsed_ms,
            "headers": dict(list(response.headers.items())[:30]),
            "body_excerpt": excerpt,
            "body_truncated": len(response.text or "") > _BODY_CAP,
        },
    )


def mirror_debug_status(store: TaskStore, record: LabExperimentRecord) -> LabExperimentRecord:
    """Reflect the linked debug task's state onto the experiment.

    A debug experiment's investigation lives in its task; the lab
    record is a mirror, refreshed on read — the task remains the
    source of truth (its own timeline carries the evidence).
    """
    if record.kind != "debug" or record.task_id is None or record.status != "running":
        return record
    task = store.get_task(record.owner_user_id, record.task_id)
    if task is None:
        return record
    if task.status == "completed":
        return _finish(
            store,
            record,
            status="completed",
            outputs={"task_id": task.id, "task_status": task.status},
        )
    if task.status in ("failed", "cancelled", "rejected", "expired"):
        return _finish(
            store,
            record,
            status="failed",
            outputs={
                "task_id": task.id,
                "task_status": task.status,
                "failure_reason": task.failure_reason,
            },
        )
    return record


__all__ = [
    "LAB_KINDS",
    "LAB_MODULES",
    "LabError",
    "create_experiment",
    "mirror_debug_status",
    "run_api_experiment",
    "run_test_experiment",
]
