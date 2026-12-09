"""The executor (Technical Spec V3 §2/§8.3; Phase 2 extensions).

The executor is where approval enforcement lives. ``execute_task``
begins with the store's consumption transaction — task approved,
granted approval present, unconsumed, unexpired, hash matching the
current plan — and only then runs the plan's P2/P3 actions:

- ``run-build`` / ``run-test`` go through the broker (the only path
  to the sandbox). Phase 1 verified the in-memory proposed file map;
  Phase 2 verifies the **actual workspace tree** once an approved
  ``apply-patch`` has run;
- ``apply-patch`` (Phase 2) materialises the task's managed
  workspace, creates an Engineering Checkpoint, then applies exactly
  the approved FileChange set — hash-verified, all-or-nothing;
- ``restore-checkpoint`` (Phase 2) returns the workspace to a
  checkpoint, under its own consumed approval (restore plans are
  server-authored, single-action);
- ``push-pr`` runs only through the injected push function (wired by
  the API layer to the GitHub machinery) and only with the exact
  repo/branch/change set the approval covers;
- debug tasks (Phase 2) run their ``purpose=reproduce`` actions
  first, against the unmodified snapshot: if the error does not
  reproduce, the fix is **not** applied and the task reports that
  honestly with the evidence gathered.

P0/P1 actions were performed during planning and are already
recorded. A failing test run fails the TestRun, not the task (§5.1):
the task completes with the results attached — and, when the failure
follows an apply, with a ``verification.failed`` event naming the
recovery paths (one fix re-plan, or checkpoint restore).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from apps.api.core.agent import file_contents_from_index
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.redaction import redact_text, redact_value
from apps.api.core.task_store import (
    ApprovalRecord,
    PlanRecord,
    TaskRecord,
    TaskStore,
    TestRunRecord,
)

from packages.agent_engine import broker as broker_module
from packages.agent_engine import verification
from packages.agent_engine import workspace as workspace_module

PushFn = Callable[..., Awaitable[dict[str, Any]]]
# Plugin tool runner (T14): called with (owner_user_id, tool_name,
# arguments) and returns {"status", "summary", "error"}. Injected by
# the API layer so the executor never imports the HTTP machinery;
# plugin failures come back as failed results, never exceptions.
PluginFn = Callable[..., Awaitable[dict[str, Any]]]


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


def _block_action(
    store: TaskStore,
    *,
    task: TaskRecord,
    plan: PlanRecord,
    approval: ApprovalRecord,
    action: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    execution_id = _start_execution(
        store, task=task, plan=plan, approval=approval, action=action
    )
    _finish_execution(store, execution_id, status="blocked", summary=None, error=reason)
    return {"action_id": action["action_id"], "tool": action["tool"], "status": "blocked"}


async def _run_plugin_action(
    store: TaskStore,
    *,
    task: TaskRecord,
    plan: PlanRecord,
    approval: ApprovalRecord,
    action: dict[str, Any],
    plugin_fn: PluginFn | None,
) -> dict[str, Any]:
    """Execute one plugin action with failure isolation (T14).

    The plugin runner's outcome — including a crashing or unreachable
    plugin — is recorded on this action's own tool execution; nothing
    a plugin does can raise into the orchestrator.
    """
    if plugin_fn is None:
        return _block_action(
            store,
            task=task,
            plan=plan,
            approval=approval,
            action=action,
            reason="plugin execution is not available on this deployment",
        )
    execution_id = _start_execution(
        store, task=task, plan=plan, approval=approval, action=action
    )
    try:
        outcome = await plugin_fn(
            task.owner_user_id, str(action["tool"]), dict(action.get("arguments") or {})
        )
        status = str(outcome.get("status") or "failed")
        summary = outcome.get("summary")
        error = outcome.get("error")
    except Exception as exc:  # noqa: BLE001 - a plugin must never crash the engine
        status, summary, error = "failed", None, f"plugin runner error: {exc}"
    _finish_execution(
        store,
        execution_id,
        status=status,
        summary=str(summary) if summary else None,
        error=str(error) if error else None,
    )
    store.append_event(
        owner_user_id=task.owner_user_id,
        project_id=task.project_id,
        session_id=task.session_id,
        task_id=task.id,
        plan_id=plan.id,
        approval_id=approval.id,
        event_type="plugin.tool_executed",
        actor="executor",
        payload={
            "tool": action["tool"],
            "action_id": action["action_id"],
            "status": status,
        },
    )
    return {"action_id": action["action_id"], "tool": action["tool"], "status": status}


async def execute_task(
    store: TaskStore,
    *,
    task: TaskRecord,
    repo: IngestedRepo,
    provider: Any,
    build_timeout_seconds: int = 120,
    install_timeout_seconds: int = 180,
    push_fn: PushFn | None = None,
    plugin_fn: PluginFn | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Consume the approval and execute the plan's P2/P3 actions.

    Raises TaskStoreError subclasses from the consumption checks
    (approval_missing / approval_consumed / plan_hash_mismatch /
    task_not_approved / approval_expired) before anything runs.
    """
    plan, approval = store.consume_for_execution(task)
    plan_data = plan.plan_data()
    actions = plan_data.get("actions", [])
    executable = [a for a in actions if a.get("permission") in ("P2", "P3")]
    # Specialist subset enforcement (T12): when this plan was
    # produced under a specialist assignment, its persisted metadata
    # carries the allowed tool set, and any executable action outside
    # it is REFUSED here — the same layer that enforces approvals —
    # even though the approval above was granted for the parent task.
    # The refusal is a blocked tool execution plus a
    # specialist.tool_refused event: visible, never silent.
    specialist_meta = plan_data.get("specialist")
    if not isinstance(specialist_meta, dict):
        specialist_meta = None
    refused_results: list[dict[str, Any]] = []
    if specialist_meta is not None:
        allowed = {str(t) for t in specialist_meta.get("allowed_tools") or []}
        kept: list[dict[str, Any]] = []
        for action in executable:
            if action.get("tool") in allowed:
                kept.append(action)
                continue
            reason = (
                f"refused: tool {action.get('tool')} is outside the "
                f"{specialist_meta.get('name', 'specialist')} tool subset "
                f"for assignment {specialist_meta.get('assignment_id')}"
            )
            refused = _block_action(
                store, task=task, plan=plan, approval=approval, action=action, reason=reason
            )
            refused_results.append(refused)
            store.append_event(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=plan.id,
                approval_id=approval.id,
                event_type="specialist.tool_refused",
                actor="executor",
                payload={
                    "specialist_name": specialist_meta.get("name"),
                    "specialist_slug": specialist_meta.get("slug"),
                    "assignment_id": specialist_meta.get("assignment_id"),
                    "tool": action.get("tool"),
                    "action_id": action.get("action_id"),
                    "reason": reason,
                },
            )
        executable = kept
    # Plugin actions (T14): plugin:<slug>:<tool> actions run through
    # the injected plugin runner, each with its own execution record.
    # A plugin failure fails its own record only — it never aborts
    # the plan or the task engine (failure isolation, Capability 10).
    from packages.agent_engine import plugins as plugin_bridge

    plugin_actions = [a for a in executable if plugin_bridge.is_plugin_tool(str(a.get("tool")))]
    if plugin_actions:
        executable = [a for a in executable if a not in plugin_actions]
    changes = store.list_file_changes(task.owner_user_id, task.id, plan_id=plan.id)
    results: list[dict[str, Any]] = list(refused_results)
    for action in plugin_actions:
        results.append(
            await _run_plugin_action(
                store, task=task, plan=plan, approval=approval, action=action, plugin_fn=plugin_fn
            )
        )
    try:
        restore_actions = [a for a in executable if a["tool"] == "restore-checkpoint"]
        if restore_actions:
            for action in restore_actions:
                results.append(
                    _run_restore(
                        store,
                        task=task,
                        plan=plan,
                        approval=approval,
                        action=action,
                        workspace_root=workspace_root,
                    )
                )
        else:
            results.extend(
                await _execute_change_plan(
                    store,
                    task=task,
                    plan=plan,
                    approval=approval,
                    executable=executable,
                    changes=changes,
                    repo=repo,
                    provider=provider,
                    build_timeout_seconds=build_timeout_seconds,
                    install_timeout_seconds=install_timeout_seconds,
                    push_fn=push_fn,
                    workspace_root=workspace_root,
                )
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

    if specialist_meta is not None:
        store.append_event(
            owner_user_id=task.owner_user_id,
            project_id=task.project_id,
            session_id=task.session_id,
            task_id=task.id,
            plan_id=plan.id,
            approval_id=approval.id,
            event_type="specialist.execution_completed",
            actor="executor",
            payload={
                "specialist_name": specialist_meta.get("name"),
                "specialist_slug": specialist_meta.get("slug"),
                "assignment_id": specialist_meta.get("assignment_id"),
                "outcomes": {r["action_id"]: r["status"] for r in results},
            },
        )
        assignment_id = specialist_meta.get("assignment_id")
        if assignment_id:
            store.update_agent_assignment(
                task.owner_user_id, str(assignment_id), {"status": "completed"}
            )
    current = store.get_task(task.owner_user_id, task.id)
    assert current is not None
    if current.status == "executing":
        current = store.transition_task(current, to_status="verifying")
    if current.status == "verifying":
        completed_payload: dict[str, Any] = {
            "plan_version": plan.version,
            "actions_executed": len(results),
            "outcomes": {r["action_id"]: r["status"] for r in results},
        }
        if specialist_meta is not None:
            completed_payload["specialist_name"] = specialist_meta.get("name")
            completed_payload["specialist_slug"] = specialist_meta.get("slug")
            completed_payload["assignment_id"] = specialist_meta.get("assignment_id")
        store.transition_task(
            current,
            to_status="completed",
            event_type="task.completed",
            payload=completed_payload,
        )
    return {"plan_id": plan.id, "plan_version": plan.version, "results": results}


async def _execute_change_plan(
    store: TaskStore,
    *,
    task: TaskRecord,
    plan: PlanRecord,
    approval: ApprovalRecord,
    executable: list[dict[str, Any]],
    changes: list[Any],
    repo: IngestedRepo,
    provider: Any,
    build_timeout_seconds: int,
    install_timeout_seconds: int,
    push_fn: PushFn | None,
    workspace_root: str | Path | None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    run_actions = [a for a in executable if a["tool"] in ("run-build", "run-test")]
    repro_actions = [
        a
        for a in run_actions
        if task.kind == "debug" and (a.get("arguments") or {}).get("purpose") == "reproduce"
    ]
    verification_actions = [a for a in run_actions if a not in repro_actions]
    apply_actions = [a for a in executable if a["tool"] == "apply-patch"]
    handled = {a["action_id"] for a in run_actions + apply_actions}

    skip_rest: str | None = None
    if repro_actions:
        snapshot_map = verification.proposed_file_map(repo, [])
        repro_results, repro_runs = await _run_verification(
            store,
            task=task,
            plan=plan,
            approval=approval,
            actions=repro_actions,
            file_map=snapshot_map,
            provider=provider,
            build_timeout_seconds=build_timeout_seconds,
            install_timeout_seconds=install_timeout_seconds,
        )
        results.extend(repro_results)
        skip_rest = _record_reproduction(
            store, task=task, plan=plan, approval=approval, runs=repro_runs
        )

    applied = False
    checkpoint_id: str | None = None
    if skip_rest is None:
        for action in apply_actions:
            fresh = store.get_task(task.owner_user_id, task.id)
            if fresh is None or fresh.status == "cancelled":
                break
            applied_result, checkpoint = _run_apply(
                store,
                task=task,
                plan=plan,
                approval=approval,
                action=action,
                repo=repo,
                workspace_root=workspace_root,
            )
            results.append(applied_result)
            applied = True
            checkpoint_id = checkpoint.id if checkpoint is not None else checkpoint_id
    else:
        for action in apply_actions:
            results.append(
                _block_action(
                    store, task=task, plan=plan, approval=approval, action=action, reason=skip_rest
                )
            )

    if verification_actions:
        if skip_rest is not None:
            for action in verification_actions:
                results.append(
                    _block_action(
                        store,
                        task=task,
                        plan=plan,
                        approval=approval,
                        action=action,
                        reason=skip_rest,
                    )
                )
        else:
            if applied:
                workspace = store.get_workspace(task.owner_user_id, task.id)
                assert workspace is not None and workspace_root is not None
                file_map: dict[str, str] | None = workspace_module.read_tree(
                    workspace_module.workspace_path(workspace_root, workspace)
                )
            else:
                file_map = verification.proposed_file_map(repo, changes)
            verify_results, verify_runs = await _run_verification(
                store,
                task=task,
                plan=plan,
                approval=approval,
                actions=verification_actions,
                file_map=file_map,
                provider=provider,
                build_timeout_seconds=build_timeout_seconds,
                install_timeout_seconds=install_timeout_seconds,
            )
            results.extend(verify_results)
            if applied and any(r.status in ("failed", "error") for r in verify_runs):
                store.append_event(
                    owner_user_id=task.owner_user_id,
                    project_id=task.project_id,
                    session_id=task.session_id,
                    task_id=task.id,
                    plan_id=plan.id,
                    approval_id=approval.id,
                    event_type="verification.failed",
                    actor="executor",
                    payload={
                        "checkpoint_id": checkpoint_id,
                        "test_run_ids": [r.id for r in verify_runs],
                        "recovery_options": ["fix_replan", "checkpoint_restore"],
                    },
                )

    for action in executable:
        if action["action_id"] in handled:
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
            results.append(
                _block_action(
                    store,
                    task=task,
                    plan=plan,
                    approval=approval,
                    action=action,
                    reason=f"no executor handler for tool {action['tool']}",
                )
            )
    return results


def _record_reproduction(
    store: TaskStore,
    *,
    task: TaskRecord,
    plan: PlanRecord,
    approval: ApprovalRecord,
    runs: list[TestRunRecord],
) -> str | None:
    """Judge the debug reproduction phase from its TestRuns.

    Returns None when the error reproduced (execution continues), or
    the block reason for the remaining actions. The evidence — the
    commands and their outcomes — is recorded either way; a root
    cause is never asserted for an error that did not reproduce.
    """
    evidence = [
        {"test_run_id": r.id, "command": r.command, "status": r.status} for r in runs
    ]
    if any(r.status == "failed" for r in runs):
        store.append_event(
            owner_user_id=task.owner_user_id,
            project_id=task.project_id,
            session_id=task.session_id,
            task_id=task.id,
            plan_id=plan.id,
            approval_id=approval.id,
            event_type="debug.reproduced",
            actor="executor",
            payload={"evidence": evidence},
        )
        return None
    if runs and all(r.status == "passed" for r in runs):
        store.append_event(
            owner_user_id=task.owner_user_id,
            project_id=task.project_id,
            session_id=task.session_id,
            task_id=task.id,
            plan_id=plan.id,
            approval_id=approval.id,
            event_type="debug.not_reproduced",
            actor="executor",
            payload={"evidence": evidence},
        )
        return (
            "the reported error did not reproduce: the reproduction command "
            "passed on the unmodified snapshot, so no fix was applied"
        )
    store.append_event(
        owner_user_id=task.owner_user_id,
        project_id=task.project_id,
        session_id=task.session_id,
        task_id=task.id,
        plan_id=plan.id,
        approval_id=approval.id,
        event_type="debug.reproduction_inconclusive",
        actor="executor",
        payload={"evidence": evidence},
    )
    return (
        "reproduction was inconclusive (the sandbox could not run the "
        "reproduction command); no fix was applied"
    )


def _run_apply(
    store: TaskStore,
    *,
    task: TaskRecord,
    plan: PlanRecord,
    approval: ApprovalRecord,
    action: dict[str, Any],
    repo: IngestedRepo,
    workspace_root: str | Path | None,
) -> tuple[dict[str, Any], Any]:
    """apply-patch: checkpoint first, then the approved change set."""
    execution_id = _start_execution(
        store, task=task, plan=plan, approval=approval, action=action
    )
    if workspace_root is None:
        _finish_execution(
            store,
            execution_id,
            status="blocked",
            summary=None,
            error="apply-patch is unavailable: no workspace root is configured",
        )
        return (
            {"action_id": action["action_id"], "tool": "apply-patch", "status": "blocked"},
            None,
        )
    change_ids = [str(c) for c in (action.get("arguments") or {}).get("change_ids") or []]
    changes = [
        c
        for c in store.list_file_changes(task.owner_user_id, task.id, plan_id=plan.id)
        if c.id in set(change_ids)
    ]
    problem: str | None = None
    if not changes or {c.id for c in changes} != set(change_ids):
        problem = "the approved change set is incomplete or missing"
    elif any(c.status != "approved" for c in changes):
        problem = "a change in the approved set is not in the approved state"
    if problem is not None:
        _finish_execution(store, execution_id, status="failed", summary=None, error=problem)
        raise ExecutorError(problem)
    # A superseding plan (e.g. the one permitted fix re-plan after a
    # failed verification) executes against a fresh snapshot
    # materialisation: its patches are written against the snapshot,
    # and the previously applied state survives in its checkpoint.
    prior_applied = any(
        c.status == "applied"
        for c in store.list_file_changes(task.owner_user_id, task.id)
        if c.plan_id != plan.id
    )
    workspace = workspace_module.materialise_workspace(
        store, task=task, repo=repo, workspace_root=workspace_root, fresh=prior_applied
    )
    if prior_applied:
        store.append_event(
            owner_user_id=task.owner_user_id,
            project_id=task.project_id,
            session_id=task.session_id,
            task_id=task.id,
            plan_id=plan.id,
            approval_id=approval.id,
            event_type="workspace.reset",
            actor="executor",
            payload={"reason": "superseding_plan_re_materialised_from_snapshot"},
        )
    checkpoint = workspace_module.create_checkpoint(
        store, task=task, plan=plan, workspace=workspace, workspace_root=workspace_root
    )
    try:
        real_diffs = workspace_module.apply_changes(
            workspace=workspace,
            workspace_root=workspace_root,
            changes=changes,
            snapshot_contents=file_contents_from_index(repo.index),
        )
    except workspace_module.WorkspaceError as exc:
        _finish_execution(
            store, execution_id, status="failed", summary=None, error=str(exc)
        )
        raise ExecutorError(str(exc)) from exc
    for change in changes:
        store.mark_file_change_applied(
            task=task, change=change, applied_diff=real_diffs[change.file_path]
        )
    store.set_workspace_status(workspace.id, "applied")
    _finish_execution(
        store,
        execution_id,
        status="succeeded",
        summary=(
            f"Applied {len(changes)} approved change(s) to the task workspace; "
            f"checkpoint {checkpoint.id} protects the pre-change tree."
        ),
        error=None,
    )
    return (
        {"action_id": action["action_id"], "tool": "apply-patch", "status": "succeeded"},
        checkpoint,
    )


def _run_restore(
    store: TaskStore,
    *,
    task: TaskRecord,
    plan: PlanRecord,
    approval: ApprovalRecord,
    action: dict[str, Any],
    workspace_root: str | Path | None,
) -> dict[str, Any]:
    """restore-checkpoint: return the workspace to a checkpoint.

    Runs only inside execute_task, i.e. only after the consumption
    transaction has verified this restore plan's own granted,
    unexpired, hash-matching approval.
    """
    execution_id = _start_execution(
        store, task=task, plan=plan, approval=approval, action=action
    )
    if workspace_root is None:
        _finish_execution(
            store,
            execution_id,
            status="blocked",
            summary=None,
            error="restore is unavailable: no workspace root is configured",
        )
        return {"action_id": action["action_id"], "tool": "restore-checkpoint", "status": "blocked"}
    checkpoint_id = str((action.get("arguments") or {}).get("checkpoint_id") or "")
    checkpoint = store.get_checkpoint(task.owner_user_id, checkpoint_id)
    workspace = store.get_workspace(task.owner_user_id, task.id)
    problem: str | None = None
    if checkpoint is None or checkpoint.task_id != task.id:
        problem = "checkpoint not found for this task"
    elif checkpoint.status != "active":
        problem = "checkpoint has already been restored"
    elif workspace is None:
        problem = "the task has no workspace to restore"
    if problem is not None:
        _finish_execution(store, execution_id, status="failed", summary=None, error=problem)
        raise ExecutorError(problem)
    assert checkpoint is not None and workspace is not None
    # Per-change-set restore (Rev 2.0): only the files of the change
    # set this checkpoint protected are rolled back; unrelated work
    # elsewhere in the tree is preserved.
    change_paths = [
        c.file_path
        for c in store.list_file_changes(
            task.owner_user_id, task.id, plan_id=checkpoint.plan_id
        )
    ]
    try:
        restored, removed = workspace_module.restore_checkpoint_tree(
            checkpoint=checkpoint,
            workspace=workspace,
            workspace_root=workspace_root,
            change_paths=change_paths,
        )
    except workspace_module.WorkspaceError as exc:
        _finish_execution(
            store, execution_id, status="failed", summary=None, error=str(exc)
        )
        raise ExecutorError(str(exc)) from exc
    events, _total = store.list_events(task.owner_user_id, task.id, limit=500)
    recovery = any(e.event_type == "verification.failed" for e in events)
    store.mark_checkpoint_restored(
        task=task,
        checkpoint=checkpoint,
        plan=plan,
        approval=approval,
        restored_files=restored,
        removed_files=removed,
        recovery=recovery,
    )
    store.set_workspace_status(workspace.id, "restored")
    _finish_execution(
        store,
        execution_id,
        status="succeeded",
        summary=(
            f"Workspace change set rolled back to checkpoint {checkpoint.id}: "
            f"{len(restored)} file(s) restored, {len(removed)} removed; "
            "restored files hash-verified against the checkpoint manifest; "
            "files outside the change set were not touched."
        ),
        error=None,
    )
    return {"action_id": action["action_id"], "tool": "restore-checkpoint", "status": "succeeded"}


async def _run_verification(
    store: TaskStore,
    *,
    task: TaskRecord,
    plan: PlanRecord,
    approval: ApprovalRecord,
    actions: list[dict[str, Any]],
    file_map: dict[str, str] | None,
    provider: Any,
    build_timeout_seconds: int,
    install_timeout_seconds: int,
) -> tuple[list[dict[str, Any]], list[TestRunRecord]]:
    """Run one broker verification pass for a set of run actions.

    ``file_map`` is the exact tree state to verify — the proposed
    in-memory map (Phase 1 / pre-apply), the unmodified snapshot
    (debug reproduction) or the applied workspace tree (Phase 2).
    A None map means the patch set no longer applies cleanly; every
    action's TestRun then records that honestly as an error.
    """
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

    results: list[dict[str, Any]] = []
    runs: list[TestRunRecord] = []
    if file_map is None:
        for action in actions:
            _finish_execution(
                store,
                execution_ids[action["action_id"]],
                status="failed",
                summary=None,
                error="the proposed patch set no longer applies cleanly; verification cannot run",
            )
            runs.append(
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
            )
            results.append(
                {"action_id": action["action_id"], "tool": action["tool"], "status": "failed"}
            )
        return results, runs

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
        runs.append(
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
    return results, runs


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
