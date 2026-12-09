"""Projects, repository links and sessions (Technical Spec V3 §6.2).

A project is the durable unit of work; a session is one working
sitting inside it; tasks hang off sessions. Repository links point
at repositories already ingested through the existing ingest surface
— the link stores the customer bucket the repo lives in so task
execution can find the snapshot under the caller's own isolation.
"""

from __future__ import annotations

import uuid
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from packages.agent_engine import audit as audit_writer
from packages.agent_engine import dna as dna_module
from pydantic import BaseModel, Field

from apps.api.core import customer_repos
from apps.api.core.config import settings
from apps.api.core.task_store import (
    ProjectRecord,
    RepositoryLinkRecord,
    SessionRecord,
)
from apps.api.routes import task_common as tc

router = APIRouter(tags=["projects"])
log = structlog.get_logger(__name__)


class ProjectCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    default_runtime: str = Field(default="cloud", max_length=40)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    default_runtime: str | None = Field(default=None, max_length=40)
    status: str | None = Field(default=None, max_length=20)


class LinkCreate(BaseModel):
    repo_id: str = Field(..., min_length=1, max_length=200)
    git_url: str | None = Field(default=None, max_length=2048)


class IngestLinkCreate(BaseModel):
    git_url: str = Field(..., min_length=8, max_length=2048)


class SessionCreate(BaseModel):
    project_id: str = Field(..., min_length=1, max_length=64)
    title: str | None = Field(default=None, max_length=200)


def _project_view(record: ProjectRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "name": record.name,
        "description": record.description,
        "default_runtime": record.default_runtime,
        "status": record.status,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _link_view(record: RepositoryLinkRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "project_id": record.project_id,
        "repo_id": record.repo_id,
        "provider": record.provider,
        "git_url": record.git_url,
        "default_branch": record.default_branch,
        "created_at": record.created_at,
    }


def _session_view(record: SessionRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "project_id": record.project_id,
        "title": record.title,
        "status": record.status,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


@router.post("/v1/projects", status_code=201)
async def create_project(request: Request, body: ProjectCreate) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    endpoint = "POST /v1/projects"
    key = request.headers.get("Idempotency-Key")
    payload = body.model_dump()
    replay = tc.idempotent_replay(store, owner_id=owner.id, endpoint=endpoint, key=key, payload=payload)
    if replay is not None:
        return replay
    now = tc.now_iso()
    record = store.create_project(
        {
            "id": str(uuid.uuid4()),
            "owner_user_id": owner.id,
            "name": body.name.strip(),
            "description": body.description,
            "default_runtime": body.default_runtime or "cloud",
            "status": "active",
            "created_at": now,
            "updated_at": now,
        }
    )
    view = _project_view(record)
    tc.save_idempotent(
        store, owner_id=owner.id, endpoint=endpoint, key=key, payload=payload, status_code=201, body=view
    )
    return JSONResponse(status_code=201, content=view)


@router.get("/v1/projects")
async def list_projects(request: Request) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    limit, offset = tc.pagination(request)
    records, total = store.list_projects(owner.id, limit=limit, offset=offset)
    return tc.envelope([_project_view(r) for r in records], total, limit, offset)


@router.get("/v1/projects/{project_id}")
async def get_project(request: Request, project_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    record = store.get_project(owner.id, project_id)
    if record is None:
        return tc.error(404, "project_not_found", "Project not found.")
    return _project_view(record)


@router.patch("/v1/projects/{project_id}")
async def update_project(request: Request, project_id: str, body: ProjectUpdate) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    record = store.get_project(owner.id, project_id)
    if record is None:
        return tc.error(404, "project_not_found", "Project not found.")
    values = {k: v for k, v in body.model_dump().items() if v is not None}
    if values:
        values["updated_at"] = tc.now_iso()
        record = store.update_project(owner.id, project_id, values) or record
    return _project_view(record)


def _link_repo(
    request: Request, *, owner_id: str, project_id: str, repo: customer_repos.IngestedRepo
) -> RepositoryLinkRecord | JSONResponse:
    store = tc.require_task_store(request)
    assert not isinstance(store, JSONResponse)
    customer_id = customer_repos.customer_id_for_request(request)
    existing = store.find_link(project_id, customer_id, repo.repo_id)
    if existing is not None:
        return existing
    return store.create_link(
        {
            "id": str(uuid.uuid4()),
            "project_id": project_id,
            "owner_user_id": owner_id,
            "customer_id": customer_id,
            "repo_id": repo.repo_id,
            "provider": repo.source,
            "git_url": repo.git_url,
            "default_branch": None,
            "created_at": tc.now_iso(),
        }
    )


@router.post("/v1/projects/{project_id}/repositories", status_code=201)
async def link_repository(request: Request, project_id: str, body: LinkCreate) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    customer_id = customer_repos.customer_id_for_request(request)
    bucket = customer_repos.get_customer_store(request).get(customer_id, {})
    repo = bucket.get(body.repo_id)
    if repo is None:
        return tc.error(404, "repository_not_found", "Repository not found for this caller.")
    link = _link_repo(request, owner_id=owner.id, project_id=project_id, repo=repo)
    if isinstance(link, JSONResponse):
        return link
    dna_module.refresh_project_dna(
        store, owner_user_id=owner.id, project_id=project_id, repo=repo
    )
    return JSONResponse(status_code=201, content=_link_view(link))


@router.post("/v1/projects/{project_id}/repositories/ingest", status_code=201)
async def ingest_and_link(request: Request, project_id: str, body: IngestLinkCreate) -> Any:
    """Ingest-and-link (§10.1): one call from a git URL to a linked,
    indexed repository, reusing the existing ingest machinery."""
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    from apps.api.core import quota

    customer_id = customer_repos.customer_id_for_request(request)
    quota.enforce_repo_limit(
        request, customer_id, customer_repos.repo_id_for_url(body.git_url.strip())
    )
    repo = customer_repos.ingest_repo(
        git_url=body.git_url.strip(),
        customer_id=customer_id,
        workspace_root=settings.customer_workspace_root,
        max_repo_bytes=settings.ingest_max_repo_bytes,
        clone_timeout_seconds=settings.ingest_clone_timeout_seconds,
    )
    bucket = customer_repos.get_customer_store(request)
    bucket.setdefault(customer_id, {})[repo.repo_id] = repo
    link = _link_repo(request, owner_id=owner.id, project_id=project_id, repo=repo)
    if isinstance(link, JSONResponse):
        return link
    dna_module.refresh_project_dna(
        store, owner_user_id=owner.id, project_id=project_id, repo=repo
    )
    view = _link_view(link)
    view["files_indexed"] = repo.index.stats.files_indexed
    view["chunks"] = repo.index.stats.chunks
    view["size_bytes"] = repo.size_bytes
    return JSONResponse(status_code=201, content=view)


@router.get("/v1/projects/{project_id}/repositories")
async def list_repositories(request: Request, project_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    limit, offset = tc.pagination(request)
    records, total = store.list_links(owner.id, project_id, limit=limit, offset=offset)
    return tc.envelope([_link_view(r) for r in records], total, limit, offset)


@router.delete("/v1/projects/{project_id}/repositories/{link_id}")
async def unlink_repository(request: Request, project_id: str, link_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    link = store.get_link(owner.id, link_id)
    if link is None or link.project_id != project_id:
        return tc.error(404, "repository_link_not_found", "Repository link not found.")
    store.delete_link(owner.id, link_id)
    return {"status": "unlinked", "id": link_id}


@router.post("/v1/projects/{project_id}/repositories/{link_id}/reindex")
async def reindex_repository(request: Request, project_id: str, link_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    link = store.get_link(owner.id, link_id)
    if link is None or link.project_id != project_id:
        return tc.error(404, "repository_link_not_found", "Repository link not found.")
    bucket = customer_repos.get_customer_store(request).get(link.customer_id, {})
    repo = bucket.get(link.repo_id)
    if repo is None:
        return tc.error(404, "repository_not_found", "Repository snapshot is not loaded.")
    from packages.code_intelligence import RepoIndex

    repo.index = RepoIndex.build(repo.root)
    audit_writer.record_event(
        store,
        owner_user_id=owner.id,
        project_id=project_id,
        event_type="repository.reindexed",
        actor="user",
        payload={
            "link_id": link_id,
            "repo_id": link.repo_id,
            "files_indexed": repo.index.stats.files_indexed,
            "chunks": repo.index.stats.chunks,
        },
    )
    dna_module.refresh_project_dna(
        store, owner_user_id=owner.id, project_id=project_id, repo=repo
    )
    view = _link_view(link)
    view["files_indexed"] = repo.index.stats.files_indexed
    view["chunks"] = repo.index.stats.chunks
    return view


@router.get("/v1/projects/{project_id}/dna")
async def get_project_dna(request: Request, project_id: str) -> Any:
    """Project DNA v1 (Phase 2): the project's persistent engineering
    profile — structured records with provenance, read-only."""
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    record = store.get_memory_record(owner.id, project_id, dna_module.DNA_CATEGORY)
    if record is None:
        return tc.error(
            404,
            "dna_not_found",
            "No Project DNA has been captured for this project yet.",
        )
    import json as _json

    try:
        content = _json.loads(record.content)
    except ValueError:
        content = {}
    return {
        "project_id": project_id,
        "category": record.category,
        "content": content,
        "source_task_id": record.source_task_id,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


@router.post("/v1/sessions", status_code=201)
async def create_session(request: Request, body: SessionCreate) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    project_id = body.project_id
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    now = tc.now_iso()
    record = store.create_session(
        {
            "id": str(uuid.uuid4()),
            "project_id": project_id,
            "owner_user_id": owner.id,
            "title": body.title,
            "status": "active",
            "created_at": now,
            "updated_at": now,
        }
    )
    return JSONResponse(status_code=201, content=_session_view(record))


@router.get("/v1/sessions/{session_id}")
async def get_session(request: Request, session_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    record = store.get_session(owner.id, session_id)
    if record is None:
        return tc.error(404, "session_not_found", "Session not found.")
    return _session_view(record)


@router.get("/v1/projects/{project_id}/sessions")
async def list_sessions(request: Request, project_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    limit, offset = tc.pagination(request)
    records, total = store.list_sessions(owner.id, project_id, limit=limit, offset=offset)
    return tc.envelope([_session_view(r) for r in records], total, limit, offset)


@router.post("/v1/sessions/{session_id}/close")
async def close_session(request: Request, session_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    record = store.get_session(owner.id, session_id)
    if record is None:
        return tc.error(404, "session_not_found", "Session not found.")
    record = store.close_session(owner.id, session_id) or record
    return _session_view(record)


__all__ = ["router"]
