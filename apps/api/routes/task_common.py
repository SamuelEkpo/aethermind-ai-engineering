"""Shared helpers for the Phase 1 task surface (Technical Spec V3 §6).

Principal resolution (§6.1): every endpoint resolves the caller to a
user — dashboard JWT first, then a user-minted API key (the middleware
stashes ``request.state.user_id``). Environment keys resolve to a
customer bucket only, never to a user, so they cannot use this
surface. Ownership misses are 404, not 403 (§6.1). Errors use the
``{detail, code}`` envelope.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from apps.api.core import auth, customer_repos
from apps.api.core.config import settings
from apps.api.core.persistence import UserRecord
from apps.api.core.task_store import (
    RepositoryLinkRecord,
    TaskStore,
    TaskStoreError,
    get_task_store,
)

TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "rejected", "cancelled", "expired"})


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": message, "code": code})


def store_error(exc: TaskStoreError) -> JSONResponse:
    return error(exc.status_code, exc.code, str(exc) or exc.code)


def resolve_owner(request: Request) -> UserRecord | JSONResponse:
    """Resolve the caller to an active user, or a 401 envelope."""
    try:
        return auth.get_current_user(request)
    except Exception:  # noqa: BLE001 - fall through to API-key identity
        pass
    user_id = getattr(request.state, "user_id", None)
    if isinstance(user_id, str) and user_id:
        try:
            user = auth.get_user_store(request).get_user_by_id(user_id)
        except Exception:  # noqa: BLE001
            user = None
        if user is not None and user.is_active:
            return user
    return error(401, "unauthenticated", "Authentication required.")


def require_task_store(request: Request) -> TaskStore | JSONResponse:
    """The task store, failing closed in production (§9.6): a
    production-configured app without a real database must refuse to
    enable the task surface rather than lose the audit trail."""
    store = get_task_store(request)
    if settings.is_production and not store.persistent:
        return error(
            503,
            "task_surface_unavailable",
            "The task surface requires a persistent database in production.",
        )
    return store


def github_auth_env_for(request: Request, owner_user_id: str) -> dict[str, str] | None:
    """Clone credentials for a GitHub-Connect repo rebuild, if available.

    The owner's stored (encrypted-at-rest) connection token is fetched
    server-side and handed to git via the environment only — the same
    channel as the original ingest. No connection (or a store error)
    returns None: public repos still rebuild anonymously, private ones
    fail the clone and surface as ``snapshot_unavailable``.
    """
    try:
        connection = auth.get_user_store(request).get_github_connection(owner_user_id)
    except Exception:  # noqa: BLE001 - rebuild falls back to anonymous clone
        return None
    if connection is None:
        return None
    return customer_repos.github_auth_env(connection.access_token)


def _reconcile_architecture_snapshot(
    store: TaskStore, link: RepositoryLinkRecord, repo: customer_repos.IngestedRepo
) -> None:
    """Keep the DB architecture graph honest after a snapshot rebuild.

    The stored snapshot is versioned data, never silently rewritten:
    if the rebuilt tree's state hash matches the latest snapshot's
    ``repo_state_hash``, the snapshot still describes the tree and is
    kept untouched. If it differs, the snapshot is left in place (it
    remains the record of the tree it scanned) and the divergence is
    recorded as an audit event — a fresh architecture scan is the
    existing, explicit way to produce a new snapshot version.
    """
    snapshot = store.get_latest_architecture_snapshot(
        link.owner_user_id, link.project_id, link.id
    )
    if snapshot is None:
        return
    from packages.agent_engine import audit as audit_writer
    from packages.code_intelligence.architecture import repo_state_hash

    try:
        rebuilt_hash = repo_state_hash(repo.root)
    except Exception:  # noqa: BLE001 - reconciliation is best-effort
        return
    if rebuilt_hash == snapshot.repo_state_hash:
        return
    audit_writer.record_event(
        store,
        owner_user_id=link.owner_user_id,
        project_id=link.project_id,
        event_type="repository.snapshot_stale",
        actor="system",
        payload={
            "link_id": link.id,
            "repo_id": link.repo_id,
            "snapshot_id": snapshot.id,
            "snapshot_version": snapshot.version,
            "stored_repo_state_hash": snapshot.repo_state_hash,
            "rebuilt_repo_state_hash": rebuilt_hash,
        },
    )


def resolve_repo_for_link(
    request: Request, store: TaskStore, link: RepositoryLinkRecord
) -> customer_repos.IngestedRepo | JSONResponse:
    """Resolve a link's repository snapshot, rebuilding it if lost.

    Hardening item 6: the link record is the durable artefact (it
    carries the source git URL), so a snapshot lost to a restart is
    rebuilt transparently on first touch via
    :func:`customer_repos.ensure_repo_loaded`. A source that can no
    longer be cloned yields the honest 503 ``snapshot_unavailable``
    state (recorded in the audit trail), never a 404 pretending the
    repository was never linked.
    """
    try:
        result = customer_repos.ensure_repo_loaded(
            request,
            customer_id=link.customer_id,
            repo_id=link.repo_id,
            git_url=link.git_url,
            source=link.provider,
            auth_env=(
                github_auth_env_for(request, link.owner_user_id)
                if link.provider == "github"
                else None
            ),
        )
    except customer_repos.SnapshotUnavailable as exc:
        from packages.agent_engine import audit as audit_writer

        audit_writer.record_event(
            store,
            owner_user_id=link.owner_user_id,
            project_id=link.project_id,
            event_type="repository.snapshot_unavailable",
            actor="system",
            payload={
                "link_id": link.id,
                "repo_id": link.repo_id,
                "git_url": link.git_url,
                "reason": str(exc.detail),
            },
        )
        return error(503, "snapshot_unavailable", str(exc.detail))
    if result is None:
        return error(404, "repository_not_found", "Repository snapshot is not loaded.")
    repo, rebuilt = result
    if rebuilt:
        _reconcile_architecture_snapshot(store, link, repo)
    return repo


def ensure_repo_for_key(
    request: Request, *, customer_id: str, repo_id: str
) -> tuple[customer_repos.IngestedRepo, bool] | None:
    """Snapshot resolution for the key-only surfaces (search, agent run).

    First the caller's own bucket + registry. If neither has a
    persisted source — the case for repositories that were
    ingested-and-linked before project ingests wrote registry rows —
    fall back to the caller's *own* project links, the durable record
    of that ingest, matched through the user the presented key belongs
    to. Isolation is preserved: only the key owner's links are
    consulted, and environment/master keys (no user) get no fallback.
    Raises SnapshotUnavailable when a found source cannot be rebuilt.
    """
    result = customer_repos.ensure_repo_loaded(
        request, customer_id=customer_id, repo_id=repo_id
    )
    if result is not None:
        return result
    user_id = getattr(request.state, "user_id", None)
    if not isinstance(user_id, str) or not user_id:
        return None
    try:
        store = get_task_store(request)
        projects, _total = store.list_projects(user_id, limit=200, offset=0)
        for project in projects:
            links, _count = store.list_links(user_id, project.id, limit=200, offset=0)
            for link in links:
                if link.repo_id != repo_id:
                    continue
                return customer_repos.ensure_repo_loaded(
                    request,
                    customer_id=link.customer_id,
                    repo_id=repo_id,
                    git_url=link.git_url,
                    source=link.provider,
                    auth_env=(
                        github_auth_env_for(request, link.owner_user_id)
                        if link.provider == "github"
                        else None
                    ),
                )
    except customer_repos.SnapshotUnavailable:
        raise
    except Exception:  # noqa: BLE001 - fallback is best-effort; miss = 404
        return None
    return None


def pagination(request: Request) -> tuple[int, int]:
    try:
        limit = int(request.query_params.get("limit", "50"))
    except ValueError:
        limit = 50
    try:
        offset = int(request.query_params.get("offset", "0"))
    except ValueError:
        offset = 0
    return max(1, min(limit, 200)), max(0, offset)


def envelope(data: list[Any], total: int, limit: int, offset: int) -> dict[str, Any]:
    return {"data": data, "total": total, "limit": limit, "offset": offset}


def request_hash(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def idempotent_replay(
    store: TaskStore, *, owner_id: str, endpoint: str, key: str | None, payload: Any
) -> JSONResponse | None:
    """Return the stored response for a repeated key, a 422 for a
    key reused with a different body, or None to proceed (§6.1)."""
    if not key:
        return None
    existing = store.get_idempotency(owner_id, endpoint, key)
    if existing is None:
        return None
    if existing.request_hash != request_hash(payload):
        return error(
            422,
            "idempotency_key_reused",
            "This Idempotency-Key was already used with a different request body.",
        )
    return JSONResponse(status_code=existing.status_code, content=json.loads(existing.response_json))


def save_idempotent(
    store: TaskStore,
    *,
    owner_id: str,
    endpoint: str,
    key: str | None,
    payload: Any,
    status_code: int,
    body: dict[str, Any],
) -> None:
    if not key:
        return
    store.save_idempotency(
        {
            "owner_user_id": owner_id,
            "endpoint": endpoint,
            "key": key,
            "request_hash": request_hash(payload),
            "response_json": json.dumps(body),
            "status_code": status_code,
            "created_at": now_iso(),
        }
    )


__all__ = [
    "TERMINAL_TASK_STATUSES",
    "envelope",
    "error",
    "idempotent_replay",
    "now_iso",
    "pagination",
    "request_hash",
    "require_task_store",
    "resolve_owner",
    "save_idempotent",
    "store_error",
]
