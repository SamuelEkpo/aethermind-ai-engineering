"""The executor (Technical Spec V3 §2/§8.3).

The executor is where approval enforcement lives. ``execute_task``
begins with the store's consumption transaction — task approved,
granted approval present, unconsumed, unexpired, hash matching the
current plan — and only then runs the plan's P2/P3 actions:

- ``run-build`` / ``run-test`` go through the broker (the only path
  to the sandbox), against the in-memory proposed file map;
- ``push-pr`` runs only through the injected push function (wired by
  the API layer to the GitHub machinery) and only with the exact
  repo/branch/change set the approval covers;
- ``apply-patch`` has **no handler** in Phase 1 (§10.3): if such an
  action somehow reaches execution it is recorded ``blocked``.

P0/P1 actions were performed during planning and are already
recorded. A failing test run fails the TestRun, not the task (§5.1):
the task completes with the results attached.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.redaction import redact_text, redact_value
from apps.api.core.task_store import (
    ApprovalRecord,
    PlanRecord,
    TaskRecord,
    TaskStore,
)

from packages.agent_engine import broker as broker_module
from packages.agent_engine import verification

PushFn = Callable[..., Awaitable[dict[str, Any]]]


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


class ExecutorError(Exception):
    """Execution failed unexpectedly; the task has been marked failed."""


def _start_execution(
    store: TaskStore, *, task: TaskRecord, plan: PlanRecord, approval: ApprovalRecord, action: dict[str, Any]
) -> str:
    execution_id = str(uuid.uuid4())
    store.create_tool_execution(
        {
            "id": execution_id,
            "task_id": task.id,
            "plan_id": plan.id,
            "approval_id": approval.id,
            "owner_user_id": task.owner_user_id,
            "action_id": action["action_id"],
            "tool": action["tool"],
            "permission_level": action["permission"],
            "arguments_json": json.dumps(redact_value(action.get("arguments", {})), sort_keys=True),
            "status": "running",
            "result_summary": None,
            "error": None,
            "started_at": _now_iso(),
            "finished_at": None,
        }
    )
    return execution_id


def _finish_execution(
    store: TaskStore, execution_id: str, *, status: str, summary: str | None, error: str | None
) -> None:
    store.update_tool_execution(
        execution_id,
        {
            "status": status,
            "result_summary": redact_text(summary)[:2000] if summary else None,
            "error": redact_text(error)[:2000] if error else None,
            "finished_at": _now_iso(),
        },
    )


def _test_run_outcome(
    outcome: broker_module.BrokerOutcome, command: str
) -> tuple[str, int | None, str]:
    """Map a broker outcome onto one action's TestRun (status, exit, note)."""
    if outcome.status == "sandbox_unavailable":
        return "error", None, "sandbox unavailable; nothing was executed"
    if outcome.status == "passed":
        if command in outcome.commands:
            return "passed", 0, "command completed successfully"
        return "skipped", None, "command not run by the sandbox for this stack"
    if outcome.status == "failed":
        if command in outcome.commands:
            return "failed", 1, "command exited non-zero"
        return "skipped", None, "command not run by the sandbox for this stack"
    return "skipped", None, f"sandbox outcome: {outcome.status}"


async def execute_task(
    store: TaskStore,
    *,
    task: TaskRecord,
    repo: IngestedRepo,
    provider: Any,
    build_timeout_seconds: int = 120,
    install_timeout_seconds: int = 180,
    push_fn: PushFn | None = None,
) -> dict[str, Any]:
    """Consume the approval and execute the plan's P2/P3 actions.

    Raises TaskStoreError subclasses from the consumption checks
    (approval_missing / approval_consumed / plan_hash_mismatch /
    task_not_approved / approval_expired) before anything runs.
    """
    plan, approval = store.consume_for_execution(task)
    actions = plan.plan_data().get("actions", [])
    executable = [a for a in actions if a.get("permission") in ("P2", "P3")]
    changes = store.list_file_changes(task.owner_user_id, task.id, plan_id=plan.id)
    results: list[dict[str, Any]] = []
    try:
        verification_actions = [
            a for a in executable if a["tool"] in ("run-build", "run-test")
        ]
        if verification_actions:
            results.extend(
                await _run_verification(
                    store,
                    task=task,
                    plan=plan,
                    approval=approval,
                    actions=verification_actions,
                    repo=repo,
                    changes=changes,
                    provider=provider,
                    build_timeout_seconds=build_timeout_seconds,
                    install_timeout_seconds=install_timeout_seconds,
                )
            )
        for action in executable:
            if action["tool"] in ("run-build", "run-test"):
                continue
            fresh = store.get_task(task.owner_user_id, task.id)
            if fresh is None or fresh.status == "cancelled":
                break
            if action["tool"] == "push-pr":
                results.append(
                    await _run_push(
                        store, task=task, plan=plan, approval=approval, action=action, push_fn=push_fn
                    )
                )
            else:
                execution_id = _start_execution(
                    store, task=task, plan=plan, approval=approval, action=action
                )
                _finish_execution(
                    store,
                    execution_id,
                    status="blocked",
                    summary=None,
                    error=f"no executor handler for tool {action['tool']} in Phase 1",
                )
                results.append(
                    {"action_id": action["action_id"], "tool": action["tool"], "status": "blocked"}
                )
    except Exception as exc:  # noqa: BLE001 - mark failed, then surface
        current = store.get_task(task.owner_user_id, task.id)
        if current is not None and current.status in ("executing", "verifying"):
            store.transition_task(
                current,
                to_status="failed",
                failure_reason="execution_error",
                event_type="task.failed",
                payload={"reason": "execution_error"},
            )
        raise ExecutorError(str(exc)) from exc

    current = store.get_task(task.owner_user_id, task.id)
    assert current is not None
    if current.status == "executing":
        current = store.transition_task(current, to_status="verifying")
    if current.status == "verifying":
        store.transition_task(
            current,
            to_status="completed",
            event_type="task.completed",
            payload={
                "plan_version": plan.version,
                "actions_executed": len(results),
                "outcomes": {r["action_id"]: r["status"] for r in results},
            },
        )
    return {"plan_id": plan.id, "plan_version": plan.version, "results": results}


async def _run_verification(
    store: TaskStore,
    *,
    task: TaskRecord,
    plan: PlanRecord,
    approval: ApprovalRecord,
    actions: list[dict[str, Any]],
    repo: IngestedRepo,
    changes: list[Any],
    provider: Any,
    build_timeout_seconds: int,
    install_timeout_seconds: int,
) -> list[dict[str, Any]]:
    execution_ids: dict[str, str] = {}
    run_ids: dict[str, str] = {}
    for action in actions:
        execution_id = _start_execution(store, task=task, plan=plan, approval=approval, action=action)
        execution_ids[action["action_id"]] = execution_id
        run_id = str(uuid.uuid4())
        store.create_test_run(
            task=task,
            values={
                "id": run_id,
                "task_id": task.id,
                "plan_id": plan.id,
                "tool_execution_id": execution_id,
                "owner_user_id": task.owner_user_id,
                "command": str(action.get("arguments", {}).get("command", "")),
                "exit_code": None,
                "status": "running",
                "log_tail": None,
                "sandbox_provider": None,
                "isolation_report": None,
                "started_at": _now_iso(),
                "finished_at": None,
            },
        )
        run_ids[action["action_id"]] = run_id

    file_map = verification.proposed_file_map(repo, changes)
    results: list[dict[str, Any]] = []
    if file_map is None:
        for action in actions:
            _finish_execution(
                store,
                execution_ids[action["action_id"]],
                status="failed",
                summary=None,
                error="the proposed patch set no longer applies cleanly; verification cannot run",
            )
            store.finish_test_run(
                task=task,
                run_id=run_ids[action["action_id"]],
                values={
                    "plan_id": plan.id,
                    "status": "error",
                    "exit_code": None,
                    "log_tail": "patch set does not apply cleanly to the snapshot",
                    "finished_at": _now_iso(),
                },
            )
            results.append(
                {"action_id": action["action_id"], "tool": action["tool"], "status": "failed"}
            )
        return results

    approved_commands = [
        str(a.get("arguments", {}).get("command", "")) for a in actions
    ]
    outcome = await asyncio.to_thread(
        broker_module.run_verification,
        file_map,
        approved_commands=approved_commands,
        provider=provider,
        build_timeout_seconds=build_timeout_seconds,
        install_timeout_seconds=install_timeout_seconds,
    )
    for action in actions:
        command = str(action.get("arguments", {}).get("command", ""))
        status, exit_code, note = _test_run_outcome(outcome, command)
        store.finish_test_run(
            task=task,
            run_id=run_ids[action["action_id"]],
            values={
                "plan_id": plan.id,
                "status": status,
                "exit_code": exit_code,
                "log_tail": outcome.log_tail,
                "sandbox_provider": outcome.sandbox,
                "isolation_report": outcome.isolation,
                "finished_at": _now_iso(),
            },
        )
        execution_status = {"passed": "succeeded", "failed": "failed"}.get(status, "blocked")
        _finish_execution(
            store,
            execution_ids[action["action_id"]],
            status=execution_status,
            summary=f"{command}: {note}" if status != "failed" else None,
            error=note if status == "failed" else None,
        )
        results.append(
            {"action_id": action["action_id"], "tool": action["tool"], "status": execution_status}
        )
    return results


async def _run_push(
    store: TaskStore,
    *,
    task: TaskRecord,
    plan: PlanRecord,
    approval: ApprovalRecord,
    action: dict[str, Any],
    push_fn: PushFn | None,
) -> dict[str, Any]:
    execution_id = _start_execution(store, task=task, plan=plan, approval=approval, action=action)
    if push_fn is None:
        _finish_execution(
            store,
            execution_id,
            status="blocked",
            summary=None,
            error="push-pr is unavailable: no GitHub push wiring on this surface",
        )
        return {"action_id": action["action_id"], "tool": "push-pr", "status": "blocked"}
    outcome = await push_fn(task=task, plan=plan, approval=approval, action=action)
    if outcome.get("status") == "created":
        _finish_execution(
            store,
            execution_id,
            status="succeeded",
            summary=f"Pull request opened: {outcome.get('pr_url')}",
            error=None,
        )
        store.append_event(
            owner_user_id=task.owner_user_id,
            project_id=task.project_id,
            session_id=task.session_id,
            task_id=task.id,
            plan_id=plan.id,
            approval_id=approval.id,
            tool_execution_id=execution_id,
            event_type="pr.opened",
            actor="executor",
            payload={
                "pr_url": outcome.get("pr_url"),
                "pr_number": outcome.get("pr_number"),
                "branch": outcome.get("branch"),
            },
        )
        return {"action_id": action["action_id"], "tool": "push-pr", "status": "succeeded"}
    _finish_execution(
        store,
        execution_id,
        status="failed",
        summary=None,
        error=str(outcome.get("reason") or "push failed"),
    )
    return {"action_id": action["action_id"], "tool": "push-pr", "status": "failed"}


__all__ = ["ExecutorError", "execute_task"]
