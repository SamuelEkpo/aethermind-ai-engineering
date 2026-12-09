"""Engineering Lab API (Rev 2.0 Capability 9, T13).

A unified experiments surface over engines that already exist:
``test`` experiments run a project's build/test sequence in the
sandbox through the broker; ``debug`` experiments are carried by a
real Debugging Lab task; ``api`` experiments probe an HTTP endpoint
under the visual testing SSRF guard. Experiments are owner-scoped,
recorded with their full declared inputs (re-runnable from the
record), and written to the audit log. Modules without an engine
yet are listed as ``planned`` — never presented as working.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from apps.api.core import lab_service
from apps.api.core.config import settings
from apps.api.core.sandbox import provider_from_settings
from apps.api.core.task_store import LabExperimentRecord
from apps.api.routes import task_common as tc
from apps.api.routes.tasks import _schedule_planning

router = APIRouter(tags=["lab"])
log = structlog.get_logger(__name__)

_background: set[asyncio.Task[Any]] = set()


def _spawn(coro: Any) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


class ExperimentCreate(BaseModel):
    kind: str = Field(..., pattern="^(test|debug|api)$")
    title: str = Field(..., min_length=1, max_length=200)
    repository_id: str | None = Field(default=None, max_length=64)
    inputs: dict[str, Any] = Field(default_factory=dict)


def _experiment_view(record: LabExperimentRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "project_id": record.project_id,
        "repository_id": record.repository_id,
        "kind": record.kind,
        "title": record.title,
        "inputs": record.input_data(),
        "status": record.status,
        "outputs": record.output_data() if record.outputs_json else None,
        "task_id": record.task_id,
        "rerun_of_id": record.rerun_of_id,
        "created_at": record.created_at,
        "finished_at": record.finished_at,
    }


def _project_or_404(request: Request, store: Any, owner_id: str, project_id: str) -> Any:
    project = store.get_project(owner_id, project_id)
    if project is None:
        return tc.error(404, "project_not_found", "Project not found.")
    return project


def _link_or_404(store: Any, owner_id: str, project_id: str, link_id: str | None) -> Any:
    if not link_id:
        return tc.error(422, "repository_required", "This experiment kind requires a repository.")
    link = store.get_link(owner_id, link_id)
    if link is None or link.project_id != project_id:
        return tc.error(404, "repository_not_found", "Repository link not found for this project.")
    return link


async def _run_test(request: Request, store: Any, record: LabExperimentRecord, link: Any) -> None:
    repo = tc.resolve_repo_for_link(request, store, link)
    if isinstance(repo, JSONResponse):
        store.update_lab_experiment(
            record.owner_user_id,
            record.id,
            {
                "status": "error",
                "outputs_json": '{"reason": "snapshot_unavailable"}',
                "finished_at": tc.now_iso(),
            },
        )
        return
    await asyncio.to_thread(
        lab_service.run_test_experiment,
        store,
        record=record,
        repo_root=repo.root,
        provider=provider_from_settings(settings),
    )


async def _start_debug(
    request: Request, store: Any, owner: Any, record: LabExperimentRecord, link: Any
) -> JSONResponse | None:
    """Create the Debugging Lab task that carries this experiment."""
    inputs = record.input_data()
    session_id = str(inputs.get("session_id") or "")
    error_report = str(inputs.get("error_report") or "").strip()
    session = store.get_session(owner.id, session_id) if session_id else None
    if session is None or session.project_id != record.project_id:
        return tc.error(404, "session_not_found", "Session not found for this project.")
    if not error_report:
        return tc.error(
            422, "error_report_required", "A debug experiment requires an error report."
        )
    repo = tc.resolve_repo_for_link(request, store, link)
    if isinstance(repo, JSONResponse):
        return repo
    now = tc.now_iso()
    task = store.create_task(
        {
            "id": str(uuid.uuid4()),
            "session_id": session.id,
            "project_id": record.project_id,
            "repository_id": link.id,
            "owner_user_id": owner.id,
            "description": error_report[:4000],
            "kind": "debug",
            "status": "created",
            "current_plan_id": None,
            "failure_reason": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    store.update_lab_experiment(owner.id, record.id, {"task_id": task.id})
    _schedule_planning(request, store=store, task=task, repo=repo)
    return None


@router.get("/v1/projects/{project_id}/lab/modules")
async def list_lab_modules(request: Request, project_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    project = _project_or_404(request, store, owner.id, project_id)
    if isinstance(project, JSONResponse):
        return project
    return tc.envelope(list(lab_service.LAB_MODULES), len(lab_service.LAB_MODULES), 50, 0)


@router.post("/v1/projects/{project_id}/lab/experiments", status_code=201)
async def create_experiment(request: Request, project_id: str, body: ExperimentCreate) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    project = _project_or_404(request, store, owner.id, project_id)
    if isinstance(project, JSONResponse):
        return project

    if body.kind == "api":
        # Validate eagerly so a refused target is a client error at
        # creation, not a failed run (the visual-runs rule).
        from apps.api.core import browser_harness

        method = str(body.inputs.get("method") or "GET").upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            return tc.error(422, "lab_method_invalid", f"Unsupported method: {method}.")
        try:
            browser_harness.validate_target_url(str(body.inputs.get("url") or ""))
        except browser_harness.VisualTargetError as exc:
            return tc.error(422, "lab_target_blocked", str(exc))

    link = None
    if body.kind in ("test", "debug"):
        link = _link_or_404(store, owner.id, project_id, body.repository_id)
        if isinstance(link, JSONResponse):
            return link

    record = lab_service.create_experiment(
        store,
        owner_user_id=owner.id,
        project_id=project_id,
        repository_id=link.id if link is not None else None,
        kind=body.kind,
        title=body.title.strip(),
        inputs=body.inputs,
    )

    if body.kind == "test":
        _spawn(_run_test(request, store, record, link))
    elif body.kind == "api":
        record = await asyncio.to_thread(lab_service.run_api_experiment, store, record=record)
    elif body.kind == "debug":
        failure = await _start_debug(request, store, owner, record, link)
        if failure is not None:
            store.update_lab_experiment(
                owner.id,
                record.id,
                {"status": "error", "finished_at": tc.now_iso()},
            )
            return failure
        record = store.get_lab_experiment(owner.id, record.id) or record
    return JSONResponse(status_code=201, content=_experiment_view(record))


@router.get("/v1/projects/{project_id}/lab/experiments")
async def list_experiments(request: Request, project_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    project = _project_or_404(request, store, owner.id, project_id)
    if isinstance(project, JSONResponse):
        return project
    limit, offset = tc.pagination(request)
    records, total = store.list_lab_experiments(owner.id, project_id, limit=limit, offset=offset)
    records = [lab_service.mirror_debug_status(store, r) for r in records]
    return tc.envelope([_experiment_view(r) for r in records], total, limit, offset)


@router.get("/v1/projects/{project_id}/lab/experiments/{experiment_id}")
async def get_experiment(request: Request, project_id: str, experiment_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    record = store.get_lab_experiment(owner.id, experiment_id)
    if record is None or record.project_id != project_id:
        return tc.error(404, "experiment_not_found", "Lab experiment not found.")
    record = lab_service.mirror_debug_status(store, record)
    return _experiment_view(record)


@router.post("/v1/projects/{project_id}/lab/experiments/{experiment_id}/rerun", status_code=201)
async def rerun_experiment(request: Request, project_id: str, experiment_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    original = store.get_lab_experiment(owner.id, experiment_id)
    if original is None or original.project_id != project_id:
        return tc.error(404, "experiment_not_found", "Lab experiment not found.")
    body = ExperimentCreate(
        kind=original.kind,
        title=original.title,
        repository_id=original.repository_id,
        inputs=original.input_data(),
    )
    response = await create_experiment(request, project_id, body)
    if response.status_code == 201:
        view = json.loads(response.body)
        store.update_lab_experiment(owner.id, view["id"], {"rerun_of_id": original.id})
        view["rerun_of_id"] = original.id
        return JSONResponse(status_code=201, content=view)
    return response
