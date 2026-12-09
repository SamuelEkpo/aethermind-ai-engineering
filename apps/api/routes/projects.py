"""Projects, repository links and sessions (Technical Spec V3 §6.2).

A project is the durable unit of work; a session is one working
sitting inside it; tasks hang off sessions. Repository links point
at repositories already ingested through the existing ingest surface
— the link stores the customer bucket the repo lives in so task
execution can find the snapshot under the caller's own isolation.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from packages.agent_engine import architecture_service
from packages.agent_engine import audit as audit_writer
from packages.agent_engine import dna as dna_module
from packages.code_intelligence.architecture import module_of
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
    try:
        ensured = customer_repos.ensure_repo_loaded(
            request, customer_id=customer_id, repo_id=body.repo_id
        )
    except customer_repos.SnapshotUnavailable as exc:
        return tc.error(503, "snapshot_unavailable", str(exc.detail))
    if ensured is None:
        return tc.error(404, "repository_not_found", "Repository not found for this caller.")
    repo, _rebuilt = ensured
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
    # Persist the registry row too (hardening item 6): without it a
    # project-ingested repo had no durable source record outside the
    # link, and the boot restore could not bring it back after a
    # restart. Best-effort, exactly like /v1/repos/ingest.
    from apps.api.core import persistence

    quota.get_store(request).save_repo(
        persistence.record_for_repo(
            customer_id, repo.repo_id, repo.git_url, repo.index, repo.size_bytes
        )
    )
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
    resolved = tc.resolve_repo_for_link(request, store, link)
    if isinstance(resolved, JSONResponse):
        return resolved
    repo = resolved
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


# ---------------------------------------------------------------------------
# Architecture Intelligence (Rev 2.0 Capability 1, T3)
#
# Scans are P0 read-only analysis over the ingested snapshot: they
# run as DB-backed jobs (architecture_jobs) executed by an
# in-process worker, never blocking the request thread on a
# full-repo parse, and never modify the repository.
# ---------------------------------------------------------------------------


class ScanRequest(BaseModel):
    link_id: str | None = Field(default=None, max_length=64)


def _job_view(record: Any) -> dict[str, Any]:
    return {
        "id": record.id,
        "project_id": record.project_id,
        "link_id": record.link_id,
        "kind": record.kind,
        "status": record.status,
        "snapshot_id": record.snapshot_id,
        "error": record.error,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _snapshot_view(record: Any) -> dict[str, Any]:
    return {
        "id": record.id,
        "project_id": record.project_id,
        "link_id": record.link_id,
        "repo_id": record.repo_id,
        "version": record.version,
        "repo_state_hash": record.repo_state_hash,
        "status": record.status,
        "file_count": record.file_count,
        "symbol_count": record.symbol_count,
        "edge_count": record.edge_count,
        "summary": record.summary(),
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


async def _run_scan_job(
    *,
    store: Any,
    owner_user_id: str,
    project: Any,
    link: Any,
    repo: Any,
    job_id: str,
) -> None:
    try:
        await asyncio.to_thread(
            architecture_service.run_scan,
            store,
            owner_user_id=owner_user_id,
            project=project,
            link=link,
            repo=repo,
            job_id=job_id,
        )
    except Exception as exc:  # noqa: BLE001 - run_scan marks the job itself
        log.warning("architecture_scan_job_crashed", job_id=job_id, error=repr(exc))
        # run_scan finalises its own job row for every failure inside
        # the scan; a crash reaching here happened outside that
        # handling (e.g. the initial status update). If the job is
        # still non-terminal, close it out as failed with a real,
        # non-empty error instead of leaving it queued/running.
        try:
            job = store.get_architecture_job(owner_user_id, job_id)
            if job is not None and job.status not in ("completed", "failed"):
                store.update_architecture_job(
                    job_id,
                    {
                        "status": "failed",
                        "error": (str(exc).strip() or repr(exc))[:500],
                    },
                )
        except Exception:  # noqa: BLE001 - never mask the original crash
            log.warning("architecture_scan_crash_unrecorded", job_id=job_id)


def _schedule_scan(
    request: Request,
    *,
    store: Any,
    owner_user_id: str,
    project: Any,
    link: Any,
    repo: Any,
    job_id: str,
) -> None:
    job = asyncio.get_running_loop().create_task(
        _run_scan_job(
            store=store,
            owner_user_id=owner_user_id,
            project=project,
            link=link,
            repo=repo,
            job_id=job_id,
        )
    )
    jobs = getattr(request.app.state, "architecture_jobs", None)
    if jobs is None:
        jobs = set()
        request.app.state.architecture_jobs = jobs
    jobs.add(job)
    job.add_done_callback(jobs.discard)


def _resolve_scan_link(
    request: Request, *, owner_id: str, project_id: str, link_id: str | None
) -> Any:
    """The repository link a scan targets: the named link, else the
    project's first link. Returns a record or a JSONResponse error."""
    store = tc.require_task_store(request)
    assert not isinstance(store, JSONResponse)
    if link_id is not None:
        link = store.get_link(owner_id, link_id)
        if link is None or link.project_id != project_id:
            return tc.error(
                404, "repository_link_not_found", "Repository link not found."
            )
        return link
    links, _total = store.list_links(owner_id, project_id, limit=1, offset=0)
    if not links:
        return tc.error(
            404,
            "repository_not_linked",
            "Project has no linked repository to scan.",
        )
    return links[0]


@router.post("/v1/projects/{project_id}/architecture/scan", status_code=202)
async def scan_architecture(
    request: Request, project_id: str, body: ScanRequest | None = None
) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    project = store.get_project(owner.id, project_id)
    if project is None:
        return tc.error(404, "project_not_found", "Project not found.")
    link = _resolve_scan_link(
        request,
        owner_id=owner.id,
        project_id=project_id,
        link_id=body.link_id if body else None,
    )
    if isinstance(link, JSONResponse):
        return link
    resolved = tc.resolve_repo_for_link(request, store, link)
    if isinstance(resolved, JSONResponse):
        return resolved
    repo = resolved
    now = tc.now_iso()
    job = store.create_architecture_job(
        {
            "id": str(uuid.uuid4()),
            "project_id": project_id,
            "link_id": link.id,
            "owner_user_id": owner.id,
            "kind": "architecture_scan",
            "status": "queued",
            "snapshot_id": None,
            "error": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    _schedule_scan(
        request,
        store=store,
        owner_user_id=owner.id,
        project=project,
        link=link,
        repo=repo,
        job_id=job.id,
    )
    return JSONResponse(status_code=202, content=_job_view(job))


@router.get("/v1/projects/{project_id}/architecture/jobs/{job_id}")
async def get_architecture_job(request: Request, project_id: str, job_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    job = store.get_architecture_job(owner.id, job_id)
    if job is None or job.project_id != project_id:
        return tc.error(
            404, "architecture_job_not_found", "Architecture job not found."
        )
    return _job_view(job)


@router.get("/v1/projects/{project_id}/architecture")
async def get_architecture(request: Request, project_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    link_id = request.query_params.get("link_id")
    snapshot = store.get_latest_architecture_snapshot(owner.id, project_id, link_id)
    job = store.latest_architecture_job(owner.id, project_id)
    if snapshot is None:
        if job is not None:
            return {"project_id": project_id, "snapshot": None, "job": _job_view(job)}
        return tc.error(
            404,
            "architecture_not_found",
            "No architecture scan has been run for this project yet.",
        )
    return {
        "project_id": project_id,
        "snapshot": _snapshot_view(snapshot),
        "job": _job_view(job) if job is not None else None,
    }


@router.get("/v1/projects/{project_id}/dependencies")
async def get_dependencies(request: Request, project_id: str) -> Any:
    """The dependency graph for the latest snapshot.

    Default level is the module rollup (sized for large graphs);
    ``level=file`` returns file nodes with paginated edges.
    Confirmed vs inferred is carried on every edge.
    """
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    link_id = request.query_params.get("link_id")
    snapshot = store.get_latest_architecture_snapshot(owner.id, project_id, link_id)
    if snapshot is None:
        return tc.error(
            404,
            "architecture_not_found",
            "No architecture scan has been run for this project yet.",
        )
    edges = store.list_dependency_edges(owner.id, snapshot.id)
    level = request.query_params.get("level", "module")
    limit, offset = tc.pagination(request)
    summary = snapshot.summary()
    if level == "file":
        file_facts = snapshot.file_facts()
        nodes = [
            {
                "id": path,
                "name": path,
                "module": module_of(path),
                "external": False,
            }
            for path in sorted(file_facts)
        ]
        truncated = len(nodes) > 1000
        nodes = nodes[:1000]
        externals = sorted({e.target_path for e in edges if e.is_external})
        nodes += [
            {"id": name, "name": name, "module": None, "external": True}
            for name in externals
        ]
        edge_views = [
            {
                "source": e.source_path,
                "target": e.target_path,
                "kind": e.kind,
                "confidence": e.confidence,
                "external": bool(e.is_external),
            }
            for e in edges
        ]
        return {
            "project_id": project_id,
            "snapshot_id": snapshot.id,
            "version": snapshot.version,
            "level": "file",
            "nodes": nodes,
            "nodes_truncated": truncated,
            "edges": edge_views[offset : offset + limit],
            "total_edges": len(edge_views),
            "limit": limit,
            "offset": offset,
        }
    # Module rollup: aggregate file edges between distinct modules.
    aggregated: dict[tuple[str, str], dict[str, Any]] = {}
    for edge in edges:
        if edge.is_external:
            source = module_of(edge.source_path)
            target = edge.target_path
        else:
            source = module_of(edge.source_path)
            target = module_of(edge.target_path)
            if source == target:
                continue
        entry = aggregated.setdefault(
            (source, target), {"weight": 0, "confidence": "confirmed", "external": bool(edge.is_external)}
        )
        entry["weight"] += 1
        if edge.confidence == "inferred":
            entry["confidence"] = "inferred"
    nodes = [
        {
            "id": str(m.get("name")),
            "name": m.get("name"),
            "files": m.get("files"),
            "symbols": m.get("symbols"),
            "fan_in": m.get("fan_in"),
            "fan_out": m.get("fan_out"),
            "external": False,
        }
        for m in summary.get("modules") or []
        if isinstance(m, dict)
    ]
    nodes += [
        {"id": name, "name": name, "external": True}
        for name in sorted({e.target_path for e in edges if e.is_external})
    ]
    edge_views = [
        {
            "source": source,
            "target": target,
            "kind": "imports",
            "confidence": entry["confidence"],
            "external": entry["external"],
            "weight": entry["weight"],
        }
        for (source, target), entry in sorted(aggregated.items())
    ]
    return {
        "project_id": project_id,
        "snapshot_id": snapshot.id,
        "version": snapshot.version,
        "level": "module",
        "nodes": nodes,
        "edges": edge_views[offset : offset + limit],
        "total_edges": len(edge_views),
        "limit": limit,
        "offset": offset,
    }


@router.get("/v1/projects/{project_id}/architecture/symbols")
async def get_architecture_symbols(request: Request, project_id: str) -> Any:
    """Symbol search over the latest snapshot — architecture
    questions answered from indexed evidence (Rev 2.0 criterion)."""
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    link_id = request.query_params.get("link_id")
    snapshot = store.get_latest_architecture_snapshot(owner.id, project_id, link_id)
    if snapshot is None:
        return tc.error(
            404,
            "architecture_not_found",
            "No architecture scan has been run for this project yet.",
        )
    limit, offset = tc.pagination(request)
    query = request.query_params.get("q")
    symbols, total = store.list_code_symbols(
        owner.id, snapshot.id, query=query, limit=limit, offset=offset
    )
    views = [
        {
            "file_path": s.file_path,
            "name": s.name,
            "qualified_name": s.qualified_name,
            "kind": s.kind,
            "signature": s.signature,
            "start_line": s.start_line,
            "end_line": s.end_line,
            "parent_name": s.parent_name,
        }
        for s in symbols
    ]
    return tc.envelope(views, total, limit, offset)


class ImpactAnalyzeRequest(BaseModel):
    files: list[str] = Field(default_factory=list, max_length=200)
    symbols: list[str] = Field(default_factory=list, max_length=200)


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


@router.post("/v1/projects/{project_id}/impact/analyze", status_code=201)
async def analyze_project_impact(
    request: Request, project_id: str, body: ImpactAnalyzeRequest
) -> Any:
    """Change Impact what-if (Rev 2.0 Capability 5, T10): analyse a
    set of files/symbols against the project's latest architecture
    snapshot. Deterministic — computed purely from the stored
    dependency graph, persisted as an impact report."""
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    project = store.get_project(owner.id, project_id)
    if project is None:
        return tc.error(404, "project_not_found", "Project not found.")
    files = [f.strip() for f in body.files if f and f.strip()]
    symbols = [s.strip() for s in body.symbols if s and s.strip()]
    if not files and not symbols:
        return tc.error(
            422,
            "impact_input_empty",
            "Provide at least one file path or symbol to analyse.",
        )
    from packages.agent_engine import impact as impact_module

    record = impact_module.run_impact_analysis(
        store,
        owner_user_id=owner.id,
        project=project,
        changed_files=files,
        changed_symbols=symbols,
    )
    if record is None:
        return tc.error(
            404,
            "architecture_not_found",
            "No architecture scan has been run for this project yet — "
            "impact analysis needs the dependency graph.",
        )
    return JSONResponse(status_code=201, content=_impact_view(record))


class VisualTestCreate(BaseModel):
    target_url: str = Field(..., min_length=8, max_length=2048)
    viewport: str = Field(default="desktop", max_length=16)
    width: int | None = Field(default=None, ge=320, le=3840)
    height: int | None = Field(default=None, ge=240, le=2160)
    threshold: float = Field(default=0.01, ge=0.0, le=1.0)
    task_id: str | None = Field(default=None, max_length=64)
    test_run_id: str | None = Field(default=None, max_length=64)
    baseline_run_id: str | None = Field(default=None, max_length=64)


def _visual_view(record: Any) -> dict[str, Any]:
    return {
        "id": record.id,
        "project_id": record.project_id,
        "task_id": record.task_id,
        "test_run_id": record.test_run_id,
        "target_url": record.target_url,
        "viewport": record.viewport,
        "viewport_width": record.viewport_width,
        "viewport_height": record.viewport_height,
        "status": record.status,
        "is_baseline": bool(record.is_baseline),
        "baseline_run_id": record.baseline_run_id,
        "diff_ratio": record.diff_ratio,
        "threshold": record.threshold,
        "has_capture": record.capture_path is not None,
        "has_diff": record.diff_path is not None,
        "error": record.error,
        "created_at": record.created_at,
        "finished_at": record.finished_at,
    }


def _visual_run_or_404(request: Request, project_id: str, run_id: str) -> Any:
    """Resolve (owner, store, run) or the error response to return."""
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    run = store.get_visual_run(owner.id, run_id)
    if run is None or run.project_id != project_id:
        return tc.error(404, "visual_run_not_found", "Visual test run not found.")
    return owner, store, run


@router.post("/v1/projects/{project_id}/visual-tests", status_code=201)
async def create_visual_test(
    request: Request, project_id: str, body: VisualTestCreate
) -> Any:
    """Visual Testing Intelligence (Rev 2.0 Capability 6, T11): capture
    a screenshot of a target URL for this project and, when a baseline
    exists for the same target+viewport, diff against it. The capture
    is synchronous and bounded by the browser harness timeout; a host
    without a browser records an honest ``unavailable`` run."""
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    project = store.get_project(owner.id, project_id)
    if project is None:
        return tc.error(404, "project_not_found", "Project not found.")
    if body.task_id is not None:
        task = store.get_task(owner.id, body.task_id)
        if task is None or task.project_id != project_id:
            return tc.error(404, "task_not_found", "Task not found.")
    if body.baseline_run_id is not None:
        baseline = store.get_visual_run(owner.id, body.baseline_run_id)
        if baseline is None or baseline.project_id != project_id:
            return tc.error(404, "visual_run_not_found", "Baseline run not found.")
    from apps.api.core import browser_harness, visual_service

    if body.viewport not in visual_service.VIEWPORTS:
        return tc.error(
            422,
            "visual_viewport_invalid",
            f"viewport must be one of: {', '.join(sorted(visual_service.VIEWPORTS))}.",
        )
    width, height = visual_service.VIEWPORTS[body.viewport]
    if body.width is not None:
        width = body.width
    if body.height is not None:
        height = body.height
    try:
        record = visual_service.run_visual_test(
            store,
            owner_user_id=owner.id,
            project_id=project_id,
            target_url=body.target_url.strip(),
            viewport=body.viewport,
            width=width,
            height=height,
            threshold=body.threshold,
            workspace_root=settings.customer_workspace_root,
            task_id=body.task_id,
            test_run_id=body.test_run_id,
            baseline_run_id=body.baseline_run_id,
        )
    except browser_harness.VisualTargetError as exc:
        return tc.error(422, "visual_target_blocked", str(exc))
    return JSONResponse(status_code=201, content=_visual_view(record))


@router.get("/v1/projects/{project_id}/visual-tests")
async def list_visual_tests(request: Request, project_id: str) -> Any:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return store
    if store.get_project(owner.id, project_id) is None:
        return tc.error(404, "project_not_found", "Project not found.")
    limit, offset = tc.pagination(request)
    runs, total = store.list_visual_runs(owner.id, project_id, limit=limit, offset=offset)
    return tc.envelope([_visual_view(r) for r in runs], total, limit, offset)


@router.get("/v1/projects/{project_id}/visual-tests/{run_id}")
async def get_visual_test(request: Request, project_id: str, run_id: str) -> Any:
    resolved = _visual_run_or_404(request, project_id, run_id)
    if isinstance(resolved, JSONResponse):
        return resolved
    _owner, _store, run = resolved
    return _visual_view(run)


@router.post("/v1/projects/{project_id}/visual-tests/{run_id}/set-baseline")
async def set_visual_baseline(request: Request, project_id: str, run_id: str) -> Any:
    """Designate a captured run as the baseline for its
    (project, target, viewport); later runs diff against it."""
    resolved = _visual_run_or_404(request, project_id, run_id)
    if isinstance(resolved, JSONResponse):
        return resolved
    owner, store, run = resolved
    if run.capture_path is None:
        return tc.error(
            409,
            "visual_run_not_captured",
            "Only a run with a stored capture can become the baseline.",
        )
    updated = store.set_visual_baseline(owner.id, run)
    return _visual_view(updated)


@router.get("/v1/projects/{project_id}/visual-tests/{run_id}/artifacts/{kind}")
async def get_visual_artifact(
    request: Request, project_id: str, run_id: str, kind: str
) -> Any:
    """Serve a run's PNG artifacts (capture | diff | baseline) to the
    run's owner only — ownership failure is a 404, as everywhere."""
    resolved = _visual_run_or_404(request, project_id, run_id)
    if isinstance(resolved, JSONResponse):
        return resolved
    owner, store, run = resolved
    from fastapi.responses import FileResponse

    from apps.api.core import visual_service

    relative: str | None = None
    if kind == "capture":
        relative = run.capture_path
    elif kind == "diff":
        relative = run.diff_path
    elif kind == "baseline":
        if run.baseline_run_id:
            baseline = store.get_visual_run(owner.id, run.baseline_run_id)
            relative = baseline.capture_path if baseline else None
        if relative is None and run.is_baseline:
            relative = run.capture_path
    if relative is None:
        return tc.error(404, "visual_artifact_not_found", "Artifact not found.")
    path = visual_service.artifact_path(settings.customer_workspace_root, relative)
    if path is None or not path.is_file():
        return tc.error(404, "visual_artifact_not_found", "Artifact not found.")
    return FileResponse(path, media_type="image/png")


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
