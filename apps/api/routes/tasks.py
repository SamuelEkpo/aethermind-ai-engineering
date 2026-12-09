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
from packages.agent_engine import dna as dna_module
from packages.agent_engine import executor as executor_module
from packages.agent_engine import planner as planner_module
from packages.agent_engine import workspace as workspace_module
from packages.agent_engine.specialists import SpecialistProfile
from packages.model_router import GenerationRequest, GenerationResult
from pydantic import BaseModel, Field

from apps.api.core import customer_repos, quota
from apps.api.core.config import settings
from apps.api.core.routing import EXTERNAL_NAME, LOCAL_NAME, build_router, planning_pin
from apps.api.core.sandbox import provider_from_settings
from apps.api.core.task_store import (
    ApprovalRecord,
    CheckpointRecord,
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
    # "feature" (default) or "debug" — for a debug task the
    # description carries the error report (Debugging Lab, Phase 2).
    kind: str = Field(default="feature", pattern="^(feature|debug)$")


class Decision(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


class AssignmentCreate(BaseModel):
    # Identify the specialist by slug (preferred) or definition id.
    slug: str | None = Field(default=None, max_length=48)
    definition_id: str | None = Field(default=None, max_length=64)
    scope_note: str = Field(default="", max_length=2000)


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
        "kind": record.kind,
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
        "specialist": data.get("specialist"),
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
        "applied_diff": record.applied_diff,
        "status": record.status,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _checkpoint_view(record: CheckpointRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "task_id": record.task_id,
        "plan_id": record.plan_id,
        "project_id": record.project_id,
        "manifest_hash": record.manifest_hash,
        "files": record.manifest(),
        "status": record.status,
        "created_at": record.created_at,
        "restored_at": record.restored_at,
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


# Planning is the platform's most failure-exposed model call: a long
# prompt, a long structured completion, and (today) a pinned free-tier
# reasoning model whose provider latency routinely exceeds the
# backend timeout — a single pinned call failing took ALL planning
# down with ``planner_error`` while other registered models were
# healthy (diagnosed live 2026-12-09: a 512-token completion from the
# pinned model took ~45s against a 30s backend timeout, and the
# router's explicit-pin semantics allow no fallback). Planning
# therefore walks a candidate chain: the registry pin first (the
# operative default keeps its primacy, Rev 3.0 §9 traceability is
# preserved on whichever model actually serves), then the fast
# Gemini models, then every other registered external backend. A
# candidate that errors OR returns an empty completion (a reasoning
# model that burned its budget without emitting text) falls through
# to the next; planning fails only when every candidate fails.
_PLANNING_FALLBACK_PREFERENCE = ("gemini-3.5-flash-lite", "gemini-3.8-flash")


def _planning_candidates(router: Any, pin: str) -> list[str]:
    names = list(router.names)
    ordered: list[str] = []
    if pin in names:
        ordered.append(pin)
    for preferred in _PLANNING_FALLBACK_PREFERENCE:
        if preferred in names and preferred not in ordered:
            ordered.append(preferred)
    for name in names:
        if name not in ordered and name != LOCAL_NAME:
            ordered.append(name)
    return ordered or [pin]


def _model_complete(app: Any, prompt: str) -> GenerationResult:
    """One planning completion through the gateway (MT1 contract, MT3 pin).

    Returns the structured result so the planning job can persist the
    serving provider/model onto the plan (traceability, Rev 3.0 §9).
    The pin is tried first; on failure the planning candidate chain
    (see above) degrades gracefully across the other registered
    external backends instead of failing the whole platform's
    planning on one provider's latency.
    """
    store = getattr(app.state, "task_store", None)
    model_router = build_router(app, settings, store=store)
    pin = planning_pin(app, model_router)
    request = GenerationRequest.from_prompt(
        prompt,
        max_new_tokens=settings.agent_max_new_tokens,
        temperature=0.2,
        top_k=None,
    )
    failures: dict[str, str] = {}
    last_result: GenerationResult | None = None
    for name in _planning_candidates(model_router, pin):
        try:
            result = model_router.generate_request(request, model=name)
        except Exception as exc:  # noqa: BLE001 - one bad candidate must not sink planning
            failures[name] = str(exc)
            log.warning("planning_candidate_failed", model=name, error=str(exc))
            continue
        if result.completion and result.completion.strip():
            if failures:
                result.fallback_used = True
                result.failed_backends = tuple(failures)
            return result
        failures[name] = "empty completion"
        last_result = result
        log.warning("planning_candidate_empty", model=name)
    if last_result is not None:
        # Every candidate answered but none produced text: hand the
        # planner the (empty) result so it fails exactly as it would
        # have before the chain existed — no behaviour invented.
        return last_result
    from packages.model_router import NoBackendAvailableError

    raise NoBackendAvailableError(
        "all planning candidates failed: " + "; ".join(f"{k}: {v}" for k, v in failures.items()),
        failures,
    )


async def _run_planning_job(
    *,
    store: Any,
    task: TaskRecord,
    repo: customer_repos.IngestedRepo,
    app: Any,
    usage_store: Any,
    customer_id: str,
    failure_block: str | None = None,
    specialist: SpecialistProfile | None = None,
) -> None:
    serving = planner_module.ServingIdentity()

    async def complete(prompt: str) -> str:
        raw = await asyncio.to_thread(_model_complete, app, prompt)
        if isinstance(raw, GenerationResult):
            if raw.provider:
                serving.provider = raw.provider
            if raw.model_id:
                serving.model_id = raw.model_id
            return raw.completion
        return str(raw)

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
            failure_block=failure_block,
            serving=serving,
            specialist=specialist,
        )
    except planner_module.PlannerError as exc:
        log.warning("task_planning_failed", task_id=task.id, error=str(exc))
    except Exception as exc:  # noqa: BLE001 - the task row already carries the failure
        log.warning("task_planning_crashed", task_id=task.id, error=repr(exc))


def _schedule_planning(
    request: Request,
    *,
    store: Any,
    task: TaskRecord,
    repo: Any,
    failure_block: str | None = None,
    specialist: SpecialistProfile | None = None,
) -> None:
    job = asyncio.get_running_loop().create_task(
        _run_planning_job(
            store=store,
            task=task,
            repo=repo,
            app=request.app,
            usage_store=quota.get_store(request),
            customer_id=customer_repos.customer_id_for_request(request),
            failure_block=failure_block,
            specialist=specialist,
        )
    )
    jobs = getattr(request.app.state, "planning_jobs", None)
    if jobs is None:
        jobs = set()
        request.app.state.planning_jobs = jobs
    jobs.add(job)
    job.add_done_callback(jobs.discard)


def _repo_for_task(request: Request, store: Any, owner_id: str, task: TaskRecord) -> Any:
    """The task's repository snapshot, rebuilt on first touch if lost.

    Returns an IngestedRepo, or a JSONResponse error envelope
    (404 link gone / 503 snapshot_unavailable) — callers return the
    envelope directly.
    """
    link = store.get_link(owner_id, task.repository_id)
    if link is None:
        return tc.error(
            404, "repository_not_found", "Repository link not found for this task."
        )
    return tc.resolve_repo_for_link(request, store, link)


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
    resolved = tc.resolve_repo_for_link(request, store, link)
    if isinstance(resolved, JSONResponse):
        return resolved
    repo = resolved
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
            "kind": body.kind,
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


# ---------------------------------------------------------------------------
# Specialist Agents (Rev 2.0 Capability 8, T12)
#
# A specialist is a role over this same engine: an assignment links a
# definition (data: prompt scope + a tool subset of the registry) to
# a task; planning under the assignment is scoped by the profile and
# persisted with specialist metadata; execution goes through the
# existing execute endpoint, where the executor refuses any action
# outside the subset. No standing authority: the plan still needs
# the normal action-set approval.
# ---------------------------------------------------------------------------


def _definition_view(record: Any) -> dict[str, Any]:
    return {
        "id": record.id,
        "name": record.name,
        "slug": record.slug,
        "description": record.description,
        "system_prompt_scope": record.system_prompt_scope,
        "allowed_tools": list(record.allowed_tools()),
        "model_preference": record.model_preference,
        "enabled": bool(record.enabled),
        "is_builtin": bool(record.is_builtin),
    }


def _assignment_view(store: Any, record: Any) -> dict[str, Any]:
    definition = store.get_agent_definition(record.definition_id)
    return {
        "id": record.id,
        "task_id": record.task_id,
        "definition_id": record.definition_id,
        "specialist_name": definition.name if definition else None,
        "specialist_slug": definition.slug if definition else None,
        "allowed_tools": list(definition.allowed_tools()) if definition else [],
        "scope_note": record.scope_note,
        "status": record.status,
        "plan_id": record.plan_id,
        "created_by": record.created_by,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


@router.get("/v1/agents")
async def list_agents(request: Request) -> Any:
    """List specialist definitions (seeded built-ins)."""
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    definitions = store.ensure_specialist_definitions()
    return {"data": [_definition_view(d) for d in definitions if d.enabled]}


@router.post("/v1/tasks/{task_id}/assignments", status_code=201)
async def create_assignment(request: Request, task_id: str, body: AssignmentCreate) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    store.ensure_specialist_definitions()
    definition = None
    if body.definition_id:
        definition = store.get_agent_definition(body.definition_id)
    elif body.slug:
        definition = store.get_agent_definition_by_slug(body.slug.strip())
    if definition is None or not definition.enabled:
        return tc.error(404, "specialist_not_found", "Specialist definition not found.")
    now = tc.now_iso()
    record = store.create_agent_assignment(
        {
            "id": str(uuid.uuid4()),
            "task_id": task.id,
            "definition_id": definition.id,
            "owner_user_id": owner.id,
            "scope_note": body.scope_note.strip(),
            "status": "assigned",
            "plan_id": None,
            "created_by": owner.id,
            "created_at": now,
            "updated_at": now,
        }
    )
    store.append_event(
        owner_user_id=owner.id,
        project_id=task.project_id,
        session_id=task.session_id,
        task_id=task.id,
        event_type="specialist.assigned",
        actor="user",
        payload={
            "specialist_name": definition.name,
            "specialist_slug": definition.slug,
            "assignment_id": record.id,
            "scope_note": record.scope_note,
            "allowed_tools": list(definition.allowed_tools()),
        },
    )
    return JSONResponse(status_code=201, content=_assignment_view(store, record))


@router.get("/v1/tasks/{task_id}/assignments")
async def list_assignments(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    records = store.list_agent_assignments(owner.id, task_id)
    return tc.envelope([_assignment_view(store, r) for r in records], len(records), len(records), 0)


@router.post("/v1/tasks/{task_id}/assignments/{assignment_id}/plan", status_code=202)
async def plan_assignment(request: Request, task_id: str, assignment_id: str) -> Any:
    """Run planning under an assignment: the plan is scoped by the
    specialist profile and persisted with specialist metadata, then
    follows the normal approval → execute flow."""
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    assignment = store.get_agent_assignment(owner.id, assignment_id)
    if assignment is None or assignment.task_id != task.id:
        return tc.error(404, "assignment_not_found", "Assignment not found for this task.")
    definition = store.get_agent_definition(assignment.definition_id)
    if definition is None or not definition.enabled:
        return tc.error(404, "specialist_not_found", "Specialist definition not found.")
    eligible = task.status in ("created", "awaiting_approval") or (
        task.status == "failed" and task.failure_reason == "planner_error"
    )
    if not eligible:
        return tc.error(
            409,
            "task_not_plannable",
            f"A task in status {task.status} cannot be planned under an assignment.",
        )
    repo = _repo_for_task(request, store, owner.id, task)
    if isinstance(repo, JSONResponse):
        return repo
    profile = SpecialistProfile(
        assignment_id=assignment.id,
        definition_id=definition.id,
        slug=definition.slug,
        name=definition.name,
        system_prompt_scope=definition.system_prompt_scope,
        allowed_tools=definition.allowed_tools(),
        scope_note=assignment.scope_note,
        model_preference=definition.model_preference,
    )
    store.update_agent_assignment(owner.id, assignment.id, {"status": "planning"})
    _schedule_planning(request, store=store, task=task, repo=repo, specialist=profile)
    updated = store.get_agent_assignment(owner.id, assignment.id)
    return JSONResponse(
        status_code=202, content=_assignment_view(store, updated or assignment)
    )


def _impact_view(record: Any) -> dict[str, Any]:
    return {
        "id": record.id,
        "project_id": record.project_id,
        "task_id": record.task_id,
        "plan_id": record.plan_id,
        "snapshot_id": record.snapshot_id,
        "input": record.input_data(),
        "report": record.report_data(),
        "created_at": record.created_at,
    }


@router.get("/v1/tasks/{task_id}/impact")
async def get_task_impact(request: Request, task_id: str) -> Any:
    """Change Impact report for the task's current plan (Rev 2.0
    Capability 5, T10): the latest stored report for the plan, or one
    computed on demand from the plan's proposed file changes against
    the project's latest architecture snapshot. Deterministic — no
    model call is involved."""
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
    if plan is None:
        return tc.error(404, "plan_not_found", "No plan exists for this task yet.")
    existing = store.latest_impact_report(owner.id, task_id=task.id, plan_id=plan.id)
    if existing is not None:
        return _impact_view(existing)
    changes = store.list_file_changes(owner.id, task.id, plan.id)
    files = sorted({c.file_path for c in changes})
    if not files:
        return tc.error(
            404,
            "no_proposed_changes",
            "The current plan proposes no file changes to analyse.",
        )
    project = store.get_project(owner.id, task.project_id)
    if project is None:
        return tc.error(404, "project_not_found", "Project not found.")
    from packages.agent_engine import impact as impact_module

    record = impact_module.run_impact_analysis(
        store,
        owner_user_id=owner.id,
        project=project,
        changed_files=files,
        task_id=task.id,
        plan_id=plan.id,
    )
    if record is None:
        return tc.error(
            404,
            "architecture_not_found",
            "No architecture scan has been run for this project yet — "
            "impact analysis needs the dependency graph.",
        )
    return _impact_view(record)


def _recovery_state(store: Any, owner_id: str, task: TaskRecord) -> dict[str, Any] | None:
    """Phase 2 recovery surface for a task whose post-apply
    verification failed: the options, which one was taken, and
    whether the single permitted fix re-plan is still available.
    Bounded by design — one fix proposal per failure, then stop."""
    events, _total = store.list_events(owner_id, task.id, limit=500)
    failures = [e for e in events if e.event_type == "verification.failed"]
    if not failures:
        return None
    latest = failures[-1]
    taken: str | None = None
    fix_used = False
    for event in events:
        if event.seq <= latest.seq:
            continue
        if event.event_type == "recovery.taken":
            taken = event.payload().get("path")
        elif event.event_type == "recovery.fix_requested":
            fix_used = True
    return {
        "checkpoint_id": latest.payload().get("checkpoint_id"),
        "options": ["fix_replan", "checkpoint_restore"],
        "taken": taken,
        "fix_replan_available": bool(not fix_used and taken is None),
    }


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
    recovery = _recovery_state(store, owner.id, task) if task.status == "completed" else None
    eligible = (
        task.status in ("expired", "awaiting_approval")
        or (task.status == "failed" and task.failure_reason == "planner_error")
        or (recovery is not None and recovery["fix_replan_available"])
    )
    if not eligible:
        return tc.error(
            409,
            "task_not_replannable",
            f"A task in status {task.status} cannot be re-planned.",
        )
    if recovery is not None and task.status == "completed":
        # The one permitted fix proposal for this failure: record the
        # choice (recovery.fix_requested) and plan with the failure
        # evidence in context. A second request is refused above.
        repo = _repo_for_task(request, store, owner.id, task)
        if isinstance(repo, JSONResponse):
            return repo
        failed_runs = [
            r
            for r in store.list_test_runs(owner.id, task.id)
            if r.status in ("failed", "error")
        ]
        failure_block = "\n\n".join(
            f"command: {r.command}\nstatus: {r.status}\nlog tail:\n{r.log_tail or ''}"
            for r in failed_runs[-2:]
        )
        store.append_event(
            owner_user_id=owner.id,
            project_id=task.project_id,
            session_id=task.session_id,
            task_id=task.id,
            plan_id=task.current_plan_id,
            event_type="recovery.fix_requested",
            actor="user",
            payload={"path": "fix_replan"},
        )
        _schedule_planning(
            request, store=store, task=task, repo=repo, failure_block=failure_block or None
        )
        return JSONResponse(status_code=202, content=_task_view(task))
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
    if isinstance(repo, JSONResponse):
        return repo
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
    if isinstance(repo, JSONResponse):
        return repo
    push_fn = _build_push_fn(request)

    async def _plugin_fn(owner_user_id: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from apps.api.core import plugin_service

        return await plugin_service.run_plugin_action(store, owner_user_id, tool_name, arguments)

    try:
        summary = await executor_module.execute_task(
            store,
            task=task,
            repo=repo,
            provider=provider_from_settings(settings),
            build_timeout_seconds=settings.agent_build_timeout_seconds,
            install_timeout_seconds=settings.agent_build_install_timeout_seconds,
            push_fn=push_fn,
            plugin_fn=_plugin_fn,
            workspace_root=settings.customer_workspace_root,
        )
    except TaskStoreError as exc:
        return tc.store_error(exc)
    except executor_module.ExecutorError as exc:
        return tc.error(502, "execution_failed", f"Execution failed: {exc}")
    # Project DNA refresh: completed work (decisions, known issues)
    # folds into the project profile. Best-effort by design.
    dna_module.refresh_project_dna(
        store,
        owner_user_id=owner.id,
        project_id=task.project_id,
        repo=repo,
        source_task_id=task.id,
    )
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
        try:
            ensured = customer_repos.ensure_repo_loaded(
                request,
                customer_id=link.customer_id,
                repo_id=link.repo_id,
                git_url=link.git_url,
                source=link.provider,
                auth_env=(
                    tc.github_auth_env_for(request, link.owner_user_id)
                    if link.provider == "github"
                    else None
                ),
            )
        except customer_repos.SnapshotUnavailable as exc:
            return {"status": "failed", "reason": f"repository snapshot unavailable: {exc.detail}"}
        if ensured is None:
            return {"status": "failed", "reason": "repository snapshot is not loaded"}
        repo = ensured[0]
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
    checkpoints = store.list_checkpoints(owner.id, task_id)
    workspace = store.get_workspace(owner.id, task_id)
    return {
        "task": _task_view(task),
        "plan": _plan_view(plan) if plan else None,
        "approval": _approval_view(approval) if approval else None,
        "executions": [_execution_view(e) for e in executions],
        "test_runs": [_test_run_view(r) for r in test_runs],
        "changes": [_change_view(c) for c in changes],
        "checkpoints": [_checkpoint_view(c) for c in checkpoints],
        "workspace": (
            {"status": workspace.status, "updated_at": workspace.updated_at}
            if workspace is not None
            else None
        ),
        "recovery": _recovery_state(store, owner.id, task),
    }


# ---------------------------------------------------------------------------
# Engineering Checkpoints (Phase 2): list / inspect / compare, and the
# approval-gated restore request. A restore never runs from this
# surface directly — it authors a single-action restore plan and
# issues its approval; the executor runs it only after that approval
# is granted and consumed, exactly like any other P2 action.
# ---------------------------------------------------------------------------


@router.get("/v1/tasks/{task_id}/checkpoints")
async def list_checkpoints(request: Request, task_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    records = store.list_checkpoints(owner.id, task_id)
    return tc.envelope([_checkpoint_view(r) for r in records], len(records), len(records), 0)


@router.get("/v1/tasks/{task_id}/checkpoints/{checkpoint_id}")
async def get_checkpoint(request: Request, task_id: str, checkpoint_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    checkpoint = store.get_checkpoint(owner.id, checkpoint_id)
    if checkpoint is None or checkpoint.task_id != task_id:
        return tc.error(404, "checkpoint_not_found", "Checkpoint not found.")
    view = _checkpoint_view(checkpoint)
    if request.query_params.get("compare") == "1":
        workspace = store.get_workspace(owner.id, task_id)
        if workspace is not None:
            view["compare"] = workspace_module.compare_checkpoint(
                checkpoint,
                workspace_root=settings.customer_workspace_root,
                workspace=workspace,
            )
    return view


@router.post("/v1/tasks/{task_id}/checkpoints/{checkpoint_id}/restore-request", status_code=202)
async def request_restore(request: Request, task_id: str, checkpoint_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    task = store.get_task(owner.id, task_id)
    if task is None:
        return tc.error(404, "task_not_found", "Task not found.")
    checkpoint = store.get_checkpoint(owner.id, checkpoint_id)
    if checkpoint is None or checkpoint.task_id != task_id:
        return tc.error(404, "checkpoint_not_found", "Checkpoint not found.")
    if checkpoint.status != "active":
        return tc.error(409, "checkpoint_not_active", "This checkpoint has already been restored.")
    if task.status not in ("completed", "failed"):
        return tc.error(
            409,
            "task_not_restorable",
            f"A task in status {task.status} cannot be restored to a checkpoint.",
        )
    from apps.api.core.redaction import redact_value

    plan_id = str(uuid.uuid4())
    version = store.next_plan_version(task.id)
    action = {
        "action_id": "a1",
        "step_id": "s1",
        "tool": "restore-checkpoint",
        "permission": "P2",
        "arguments": {"checkpoint_id": checkpoint.id},
        "rationale": (
            "User-requested rollback of the change set this checkpoint "
            "protects. Per-file restore; unrelated work is preserved."
        ),
    }
    actions_json = [action]
    plan_data = {
        "summary": (
            f"Restore the task workspace's protected change set to checkpoint "
            f"{checkpoint.id} (created {checkpoint.created_at}, manifest "
            f"{checkpoint.manifest_hash[:12]}…)."
        ),
        "steps": [
            {
                "id": "s1",
                "title": "Restore checkpoint",
                "detail": "Return the change set's files to their checkpoint content.",
            }
        ],
        "actions": actions_json,
        "inspection": None,
        "changes": [],
    }
    now = tc.now_iso()
    plan = store.persist_restore_plan(
        task=task,
        plan_values={
            "id": plan_id,
            "task_id": task.id,
            "owner_user_id": owner.id,
            "version": version,
            "status": "draft",
            "plan_json": json.dumps(redact_value(plan_data), sort_keys=True),
            "action_set_hash": approval_engine.action_set_hash(actions_json),
            "model_provider": None,
            "model_id": None,
            "supersedes_plan_id": task.current_plan_id,
            "created_at": now,
        },
        checkpoint_id=checkpoint.id,
    )
    approval = approval_engine.request_approval(store, task=task, plan=plan)
    updated = store.get_task(owner.id, task_id)
    return JSONResponse(
        status_code=202,
        content={
            "task": _task_view(updated or task),
            "plan": _plan_view(plan),
            "approval": _approval_view(approval),
            "checkpoint": _checkpoint_view(checkpoint),
        },
    )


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
