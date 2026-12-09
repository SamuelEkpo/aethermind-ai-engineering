"""Tasks, plans, approvals, execution and events (Technical Spec V3 §6).

Task creation returns 202 and planning runs asynchronously in-process
(the client polls the task). Approval decisions, execution and
cancellation are synchronous and enforce the §8 rules in the store /
executor — the routes only resolve ownership and shape responses.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from packages.agent_engine import approvals as approval_engine
from packages.agent_engine import executor as executor_module
from packages.agent_engine import planner as planner_module
from pydantic import BaseModel, Field

from apps.api.core import customer_repos, quota
from apps.api.core.config import settings
from apps.api.core.routing import EXTERNAL_NAME, build_router
from apps.api.core.sandbox import provider_from_settings
from apps.api.core.task_store import (
    ApprovalRecord,
    FileChangeRecord,
    PlanRecord,
    TaskRecord,
    TaskStoreError,
    TestRunRecord,
    ToolExecutionRecord,
)
from apps.api.routes import task_common as tc

router = APIRouter(tags=["tasks"])
log = structlog.get_logger(__name__)


class TaskCreate(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=64)
    repository_id: str = Field(..., min_length=1, max_length=64)
    description: str = Field(..., min_length=1, max_length=4000)


class Decision(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _task_view(record: TaskRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "session_id": record.session_id,
        "project_id": record.project_id,
        "repository_id": record.repository_id,
        "description": record.description,
        "status": record.status,
        "current_plan_id": record.current_plan_id,
        "failure_reason": record.failure_reason,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _plan_view(record: PlanRecord) -> dict[str, Any]:
    data = record.plan_data()
    return {
        "id": record.id,
        "task_id": record.task_id,
        "version": record.version,
        "status": record.status,
        "summary": data.get("summary"),
        "steps": data.get("steps", []),
        "actions": data.get("actions", []),
        "inspection": data.get("inspection"),
        "action_set_hash": record.action_set_hash,
        "model": record.model_id,
        "supersedes_plan_id": record.supersedes_plan_id,
        "created_at": record.created_at,
    }


def _approval_view(record: ApprovalRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "plan_id": record.plan_id,
        "task_id": record.task_id,
        "action_set_hash": record.action_set_hash,
        "status": record.status,
        "decided_by": record.decided_by_user_id,
        "decision_note": record.decision_note,
        "requested_at": record.requested_at,
        "expires_at": record.expires_at,
        "decided_at": record.decided_at,
        "consumed_at": record.consumed_at,
    }


def _change_view(record: FileChangeRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "task_id": record.task_id,
        "plan_id": record.plan_id,
        "file_path": record.file_path,
        "change_type": record.change_type,
        "diff": record.diff,
        "status": record.status,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _execution_view(record: ToolExecutionRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "task_id": record.task_id,
        "plan_id": record.plan_id,
        "approval_id": record.approval_id,
        "action_id": record.action_id,
        "tool": record.tool,
        "permission": record.permission_level,
        "arguments": json.loads(record.arguments_json),
        "status": record.status,
        "result_summary": record.result_summary,
        "error": record.error,
        "started_at": record.started_at,
        "finished_at": record.finished_at,
    }


def _test_run_view(record: TestRunRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "task_id": record.task_id,
        "plan_id": record.plan_id,
        "tool_execution_id": record.tool_execution_id,
        "command": record.command,
        "exit_code": record.exit_code,
        "status": record.status,
        "log_tail": record.log_tail,
        "sandbox_provider": record.sandbox_provider,
        "isolation_report": record.isolation_report,
        "started_at": record.started_at,
        "finished_at": record.finished_at,
    }


# ---------------------------------------------------------------------------
# Planning job (async in-process; R7 covers restarts)
# ---------------------------------------------------------------------------


def _model_complete(app: Any, prompt: str) -> str:
    """One model call through the existing router (external backend)."""
    model_router = build_router(app, settings)
    result = model_router.generate(
        prompt,
        model=EXTERNAL_NAME,
        max_new_tokens=settings.agent_max_new_tokens,
        temperature=0.2,
        top_k=None,
    )
    return str(result["completion"])


async def _run_planning_job(
    *,
    store: Any,
    task: TaskRecord,
    repo: customer_repos.IngestedRepo,
    app: Any,
    usage_store: Any,
    customer_id: str,
) -> None:
    async def complete(prompt: str) -> str:
        return await asyncio.to_thread(_model_complete, app, prompt)

    def charge() -> None:
        if settings.quota_enabled:
            usage_store.increment_usage(customer_id, quota.current_period(), "generation")

    try:
        await planner_module.run_planning(
            store,
            task=task,
            repo=repo,
            complete=complete,
            charge=charge,
            model_name=settings.external_llm_model or EXTERNAL_NAME,
            max_steps=settings.agent_max_steps_default,
            chunks_per_step=settings.agent_chunks_per_step,
        )
    except planner_module.PlannerError as exc:
        log.warning("task_planning_failed", task_id=task.id, error=str(exc))
    except Exception as exc:  # noqa: BLE001 - the task row already carries the failure
        log.warning("task_planning_crashed", task_id=task.id, error=repr(exc))


def _schedule_planning(request: Request, *, store: Any, task: TaskRecord, repo: Any) -> None:
    job = asyncio.get_running_loop().create_task(
        _run_planning_job(
            store=store,
            task=task,
            repo=repo,
            app=request.app,
            usage_store=quota.get_store(request),
            customer_id=customer_repos.customer_id_for_request(request),
        )
    )
    jobs = getattr(request.app.state, "planning_jobs", None)
    if jobs is None:
        jobs = set()
        request.app.state.planning_jobs = jobs
    jobs.add(job)
    job.add_done_callback(jobs.discard)


def _repo_for_task(request: Request, store: Any, owner_id: str, task: TaskRecord) -> Any:
    link = store.get_link(owner_id, task.repository_id)
    if link is None:
        return None
    bucket = customer_repos.get_customer_store(request).get(link.customer_id, {})
    return bucket.get(link.repo_id)


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@router.post("/v1/tasks", status_code=202)
async def create_task(request: Request, body: TaskCreate) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    endpoint = "POST /v1/tasks"
    key = request.headers.get("Idempotency-Key")
    payload = body.model_dump()
    replay = tc.idempotent_replay(store, owner_id=owner.id, endpoint=endpoint, key=key, payload=payload)
    if replay is not None:
        return replay
    session = store.get_session(owner.id, body.session_id)
    if session is None:
        return tc.error(404, "session_not_found", "Session not found.")
    link = store.get_link(owner.id, body.repository_id)
    if link is None or link.project_id != session.project_id:
        return tc.error(404, "repository_not_found", "Repository link not found for this session's project.")
    bucket = customer_repos.get_customer_store(request).get(link.customer_id, {})
    repo = bucket.get(link.repo_id)
    if repo is None:
        return tc.error(404, "repository_not_found", "Repository snapshot is not loaded.")
    try:
        quota.check_quota(request, "generation")
    except HTTPException as exc:
        if exc.status_code == 429:
            return tc.error(429, "quota_exceeded", "Generation quota exhausted for this period.")
        raise
    now = tc.now_iso()
    task = store.create_task(
        {
            "id": str(uuid.uuid4()),
            "session_id": session.id,
            "project_id": session.project_id,
            "repository_id": link.id,
            "owner_user_id": owner.id,
            "description": body.description.strip(),
            "status": "created",
            "current_plan_id": None,
            "failure_reason": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    view = _task_view(task)
    tc.save_idempotent(
        store, owner_id=owner.id, endpoint=endpoint, key=key, payload=payload, status_code=202, body=view
    )
    _schedule_planning(request, store=store, task=task, repo=repo)
    return JSONResponse(status_code=202, content=view)


@router.get("/v1/tasks/{task_id}")
async def get_task(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    return _task_view(task)


@router.get("/v1/tasks")
async def list_tasks(request: Request) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    limit, offset = tc.pagination(request)
    records, total = store.list_tasks(
        owner.id,
        session_id=request.query_params.get("session_id"),
        project_id=request.query_params.get("project_id"),
        status=request.query_params.get("status"),
        limit=limit,
        offset=offset,
    )
    return tc.envelope([_task_view(r) for r in records], total, limit, offset)


@router.get("/v1/tasks/{task_id}/plan")
async def get_task_plan(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    version = request.query_params.get("version")
    plan = None
    if version:
        try:
            plan = store.get_plan_by_version(owner.id, task_id, int(version))
        except ValueError:
            return tc.error(422, "invalid_version", "version must be an integer.")
    elif task.current_plan_id:
        plan = store.get_plan(owner.id, task.current_plan_id)
    if plan is None:
        return tc.error(404, "plan_not_found", "No plan exists for this task yet.")
    return _plan_view(plan)


@router.post("/v1/tasks/{task_id}/replan", status_code=202)
async def replan_task(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    eligible = task.status in ("expired", "awaiting_approval") or (
        task.status == "failed" and task.failure_reason == "planner_error"
    )
    if not eligible:
        return tc.error(
            409,
            "task_not_replannable",
            f"A task in status {task.status} cannot be re-planned.",
        )
    if task.status == "expired":
        # §5.1/§10 step 7: from expired, the owner may request a fresh
        # approval for the SAME plan version — re-issuance, not a
        # re-plan. The plan and its action set are unchanged.
        plan = store.get_plan(owner.id, task.current_plan_id) if task.current_plan_id else None
        if plan is None:
            return tc.error(404, "plan_not_found", "No plan exists for this task.")
        approval_engine.request_approval(store, task=task, plan=plan)
        updated = store.get_task(owner.id, task_id)
        return JSONResponse(status_code=202, content=_task_view(updated or task))
    repo = _repo_for_task(request, store, owner.id, task)
    if repo is None:
        return tc.error(404, "repository_not_found", "Repository snapshot is not loaded.")
    _schedule_planning(request, store=store, task=task, repo=repo)
    return JSONResponse(status_code=202, content=_task_view(task))


@router.post("/v1/tasks/{task_id}/cancel")
async def cancel_task(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    if task.status in tc.TERMINAL_TASK_STATUSES:
        return tc.error(409, "task_terminal", "A terminal task cannot be cancelled.")
    updated = store.cancel_task(task, actor="user")
    return _task_view(updated)


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------


@router.get("/v1/tasks/{task_id}/approvals")
async def list_task_approvals(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    records = store.list_approvals(owner.id, task_id)
    return tc.envelope([_approval_view(r) for r in records], len(records), len(records), 0)


@router.get("/v1/approvals/{approval_id}")
async def get_approval(request: Request, approval_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    approval = store.get_approval(owner.id, approval_id)
    if approval is None:
        return tc.error(404, "approval_not_found", "Approval not found.")
    task = store.get_task(owner.id, approval.task_id)
    if task is not None:
        plan = store.get_plan(owner.id, approval.plan_id)
        if plan is not None:
            store.expire_approval_if_lapsed(task, plan, approval)
            approval = store.get_approval(owner.id, approval_id) or approval
    return _approval_view(approval)


async def _decide(request: Request, approval_id: str, body: Decision, decision: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    endpoint = f"POST /v1/approvals/{approval_id}/{'grant' if decision == 'granted' else 'reject'}"
    key = request.headers.get("Idempotency-Key")
    payload = body.model_dump()
    replay = tc.idempotent_replay(store, owner_id=owner.id, endpoint=endpoint, key=key, payload=payload)
    if replay is not None:
        return replay
    approval = store.get_approval(owner.id, approval_id)
    if approval is None:
        return tc.error(404, "approval_not_found", "Approval not found.")
    task = store.get_task(owner.id, approval.task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    decide = approval_engine.grant if decision == "granted" else approval_engine.reject
    try:
        decided = decide(store, task=task, approval=approval, decided_by=owner.id, note=body.note)
    except TaskStoreError as exc:
        return tc.store_error(exc)
    view = _approval_view(decided)
    tc.save_idempotent(
        store, owner_id=owner.id, endpoint=endpoint, key=key, payload=payload, status_code=200, body=view
    )
    return view


@router.post("/v1/approvals/{approval_id}/grant")
async def grant_approval(request: Request, approval_id: str, body: Decision | None = None) -> Any:
    return await _decide(request, approval_id, body or Decision(), "granted")


@router.post("/v1/approvals/{approval_id}/reject")
async def reject_approval(request: Request, approval_id: str, body: Decision | None = None) -> Any:
    return await _decide(request, approval_id, body or Decision(), "rejected")


# ---------------------------------------------------------------------------
# Execution, changes, results, events
# ---------------------------------------------------------------------------


@router.post("/v1/tasks/{task_id}/execute")
async def execute_task_route(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    repo = _repo_for_task(request, store, owner.id, task)
    if repo is None:
        return tc.error(404, "repository_not_found", "Repository snapshot is not loaded.")
    push_fn = _build_push_fn(request)
    try:
        summary = await executor_module.execute_task(
            store,
            task=task,
            repo=repo,
            provider=provider_from_settings(settings),
            build_timeout_seconds=settings.agent_build_timeout_seconds,
            install_timeout_seconds=settings.agent_build_install_timeout_seconds,
            push_fn=push_fn,
        )
    except TaskStoreError as exc:
        return tc.store_error(exc)
    except executor_module.ExecutorError as exc:
        return tc.error(502, "execution_failed", f"Execution failed: {exc}")
    updated = store.get_task(owner.id, task_id)
    return {
        "task": _task_view(updated) if updated else None,
        "plan_id": summary["plan_id"],
        "plan_version": summary["plan_version"],
        "results": summary["results"],
    }


def _build_push_fn(request: Request) -> Any:
    """Wire push-pr to the existing GitHub machinery, honouring the
    exact approved arguments (repo link, branch, change-id set). The
    GitHub token is fetched server-side at push time and never leaves
    this layer (§9.3)."""

    async def push_fn(*, task: TaskRecord, plan: PlanRecord, approval: ApprovalRecord, action: dict[str, Any]) -> dict[str, Any]:
        from apps.api.core import auth, github_push, persistence
        from apps.api.core.agent import PatchProposal, changed_file_contents
        from apps.api.core.security import hash_api_key
        from apps.api.routes.agent import _full_name_for

        store = tc.require_task_store(request)
        assert not isinstance(store, JSONResponse)
        args = action.get("arguments", {})
        link = store.get_link(task.owner_user_id, task.repository_id)
        if link is None:
            return {"status": "failed", "reason": "repository link missing"}
        if args.get("repo_id") != task.repository_id or args.get("branch") is None:
            return {"status": "failed", "reason": "approved push arguments do not match this task"}
        bucket = customer_repos.get_customer_store(request).get(link.customer_id, {})
        repo = bucket.get(link.repo_id)
        if repo is None:
            return {"status": "failed", "reason": "repository snapshot is not loaded"}
        # The same eligibility rails as the legacy push-back (§6/D7):
        # GitHub-Connect repos only, an account API key, a live connection.
        if repo.source != "github":
            return {
                "status": "failed",
                "reason": "Push is only available for repositories ingested through GitHub Connect.",
            }
        full_name = _full_name_for(repo.git_url)
        if full_name is None:
            return {"status": "failed", "reason": "This repository's URL is not a github.com repository."}
        presented = request.headers.get("X-API-Key")
        user_store = auth.get_user_store(request)
        key_record = (
            user_store.get_user_key_by_hash(hash_api_key(presented)) if presented else None
        )
        if key_record is None or key_record.revoked or key_record.user_id != task.owner_user_id:
            return {
                "status": "failed",
                "reason": "Push needs one of the task owner's account API keys.",
            }
        connection = user_store.get_github_connection(key_record.user_id)
        if connection is None:
            return {"status": "failed", "reason": "GitHub is not connected for this account."}
        changes = [
            c
            for c in store.list_file_changes(task.owner_user_id, task.id, plan_id=plan.id)
            if c.id in set(args.get("change_ids") or [])
        ]
        if {c.id for c in changes} != set(args.get("change_ids") or []):
            return {"status": "failed", "reason": "approved change set is incomplete"}
        proposals = [
            PatchProposal(file=c.file_path, diff=c.diff, explanation="") for c in changes
        ]
        files = changed_file_contents(repo.index, proposals)
        if not files:
            return {"status": "failed", "reason": "the approved changes produce no file changes"}
        title = str(args.get("title") or "AetherMind changes")
        outcome = github_push.push_pull_request(
            connection.access_token,
            full_name=full_name,
            files=files,
            branch_base=str(args["branch"]),
            title=f"[AetherMind] {title}"[:240],
            body=(
                "Opened by AetherMind under an approved Phase 1 plan "
                f"(task {task.id}, plan v{plan.version})."
            ),
        )
        quota.get_store(request).save_agent_push(
            persistence.AgentPushRecord(
                id=uuid.uuid4().hex,
                user_id=task.owner_user_id,
                customer_id=link.customer_id,
                repo_id=repo.repo_id,
                repo_full_name=full_name,
                branch=outcome.branch or "",
                pr_url=outcome.pr_url,
                status=outcome.status,
                reason=outcome.reason,
                created_at=tc.now_iso(),
            )
        )
        return {
            "status": outcome.status,
            "pr_url": outcome.pr_url,
            "pr_number": outcome.pr_number,
            "branch": outcome.branch,
            "reason": outcome.reason,
        }

    return push_fn


@router.get("/v1/tasks/{task_id}/changes")
async def list_changes(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    records = store.list_file_changes(owner.id, task_id, plan_id=task.current_plan_id)
    return tc.envelope([_change_view(r) for r in records], len(records), len(records), 0)


@router.get("/v1/tasks/{task_id}/results")
async def task_results(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    plan = store.get_plan(owner.id, task.current_plan_id) if task.current_plan_id else None
    approval = None
    if plan is not None:
        approval = store.approval_for_plan(
            plan.id, ("consumed", "granted", "pending", "rejected", "expired", "invalidated")
        )
    executions = store.list_tool_executions(owner.id, task_id, plan_id=plan.id if plan else None)
    test_runs = store.list_test_runs(owner.id, task_id)
    changes = store.list_file_changes(owner.id, task_id, plan_id=plan.id if plan else None)
    return {
        "task": _task_view(task),
        "plan": _plan_view(plan) if plan else None,
        "approval": _approval_view(approval) if approval else None,
        "executions": [_execution_view(e) for e in executions],
        "test_runs": [_test_run_view(r) for r in test_runs],
        "changes": [_change_view(c) for c in changes],
    }


@router.get("/v1/tasks/{task_id}/events")
async def task_events(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    try:
        after_seq = int(request.query_params.get("after_seq", "0"))
    except ValueError:
        after_seq = 0
    limit, offset = tc.pagination(request)
    records, total = store.list_events(
        owner.id, task_id, after_seq=after_seq, limit=limit, offset=offset
    )
    data = [
        {
            "seq": r.seq,
            "id": r.id,
            "event_type": r.event_type,
            "actor": r.actor,
            "project_id": r.project_id,
            "session_id": r.session_id,
            "task_id": r.task_id,
            "plan_id": r.plan_id,
            "approval_id": r.approval_id,
            "tool_execution_id": r.tool_execution_id,
            "payload": r.payload(),
            "created_at": r.created_at,
        }
        for r in records
    ]
    return tc.envelope(data, total, limit, offset)


__all__ = ["router"]
