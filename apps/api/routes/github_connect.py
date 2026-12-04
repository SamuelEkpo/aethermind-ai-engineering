"""Connect-GitHub endpoints (under /v1/auth/github).

These live under the ``/v1/auth`` prefix because they are account
operations authenticated by the customer's JWT session — the same
reason key management lives there. The OAuth callback is the one
exception: it is a browser redirect authenticated by the signed
``state`` token instead of a header (a browser navigation cannot send
one). See apps.api.core.github_connect for the credential rules; the
stored token is never returned by any of these endpoints.
"""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from apps.api.core import auth, customer_repos, github_connect, persistence, quota
from apps.api.core.config import settings
from apps.api.core.persistence import GitHubConnectionRecord
from apps.api.core.security import hash_api_key, key_id_for_hash

router = APIRouter(prefix="/v1/auth/github", tags=["github-connect"])
log = structlog.get_logger(__name__)


class ConnectStartResponse(BaseModel):
    authorize_url: str


class GitHubStatusResponse(BaseModel):
    enabled: bool
    connected: bool
    github_login: str | None = None


class GitHubRepo(BaseModel):
    full_name: str
    name: str
    private: bool
    language: str | None = None
    clone_url: str
    updated_at: str


class GitHubRepoListResponse(BaseModel):
    repos: list[GitHubRepo]


class GitHubIngestRequest(BaseModel):
    full_name: str = Field(..., min_length=3, max_length=255)


class GitHubIngestResponse(BaseModel):
    repo_id: str
    git_url: str
    files_indexed: int
    chunks: int
    size_bytes: int
    private: bool


def _require_configured() -> None:
    if not github_connect.connect_configured():
        raise HTTPException(
            status_code=503,
            detail=(
                "GitHub connection is not configured on this deployment "
                "(the operator has not set up the Connect-GitHub OAuth app)."
            ),
        )


def _connection(request: Request, user_id: str) -> GitHubConnectionRecord:
    connection = auth.get_user_store(request).get_github_connection(user_id)
    if connection is None:
        raise HTTPException(status_code=409, detail="GitHub is not connected for this account.")
    return connection


@router.post("/connect/start", response_model=ConnectStartResponse)
def connect_start(request: Request) -> ConnectStartResponse:
    user = auth.get_current_user(request)
    _require_configured()
    return ConnectStartResponse(authorize_url=github_connect.begin_connect(user.id))


@router.get("/connect/callback")
def connect_callback(request: Request, code: str = "", state: str = "") -> RedirectResponse:
    dashboard = f"{settings.site_public_base_url}/dashboard.html"
    try:
        if not code or not state:
            raise github_connect.GitHubConnectError(400, "Missing code or state.")
        user_id = github_connect.consume_connect_state(state)
        tokens = github_connect.exchange_code(code)
        access_token = str(tokens["access_token"])
        login = github_connect.fetch_login(access_token)
        auth.get_user_store(request).save_github_connection(
            GitHubConnectionRecord(
                user_id=user_id,
                github_login=login,
                access_token=access_token,
                scope=str(tokens.get("scope") or ""),
                connected_at=datetime.now(UTC).isoformat(),
            )
        )
        log.info("github_connected", user_id=user_id, github_login=login)
        return RedirectResponse(f"{dashboard}#github=connected", status_code=302)
    except Exception as exc:  # never leak provider detail into the browser URL
        log.warning("github_connect_callback_failed", error=repr(exc))
        return RedirectResponse(f"{dashboard}#github=error", status_code=302)


@router.get("/status", response_model=GitHubStatusResponse)
def status_route(request: Request) -> GitHubStatusResponse:
    user = auth.get_current_user(request)
    connection = auth.get_user_store(request).get_github_connection(user.id)
    return GitHubStatusResponse(
        enabled=github_connect.connect_configured(),
        connected=connection is not None,
        github_login=connection.github_login if connection else None,
    )


@router.delete("/connect")
def disconnect(request: Request) -> dict[str, bool]:
    user = auth.get_current_user(request)
    store = auth.get_user_store(request)
    connection = store.get_github_connection(user.id)
    # Audit H-2: revoke at GitHub as well as deleting the local row,
    # so the token stops working everywhere — not just here. Best
    # effort: local deletion proceeds even when revocation fails.
    revoked = False
    if connection is not None:
        revoked = github_connect.revoke_token(connection.access_token)
    store.delete_github_connection(user.id)
    log.info("github_disconnected", user_id=user.id, revoked_at_github=revoked)
    return {"disconnected": True, "revoked_at_github": revoked}


@router.get("/repos", response_model=GitHubRepoListResponse)
def repos(request: Request) -> GitHubRepoListResponse:
    user = auth.get_current_user(request)
    _require_configured()
    connection = _connection(request, user.id)
    found = github_connect.list_repos(connection.access_token)
    return GitHubRepoListResponse(repos=[GitHubRepo(**repo) for repo in found])


@router.post("/repos/ingest", response_model=GitHubIngestResponse)
def ingest_github_repo(request: Request, body: GitHubIngestRequest) -> GitHubIngestResponse:
    """Clone one of the customer's GitHub repos into their repo bucket.

    The bucket is named by the caller's own API key: the dashboard
    sends its active key in ``X-API-Key``, and the key must belong to
    the JWT-authenticated user — so GitHub repos land in exactly the
    same isolation bucket as public ingestion for that key.
    """
    user = auth.get_current_user(request)
    _require_configured()
    connection = _connection(request, user.id)

    presented = request.headers.get("X-API-Key")
    if not presented:
        raise HTTPException(
            status_code=400,
            detail="Activate one of your API keys in the dashboard first (X-API-Key missing).",
        )
    key_record = auth.get_user_store(request).get_user_key_by_hash(hash_api_key(presented))
    if key_record is None or key_record.user_id != user.id or key_record.revoked:
        raise HTTPException(status_code=403, detail="That API key does not belong to your account.")
    customer_id = key_id_for_hash(key_record.key_hash)

    # Access check with the customer's own token: a repo their token
    # cannot see cannot be ingested, full stop.
    repo_info = github_connect.fetch_repo(connection.access_token, body.full_name)
    # Same per-tier repo cap as public ingestion (audit H-2). This is a
    # JWT route, so the tier comes from the account, not the request's
    # key state; the bucket is still the presented key's bucket.
    quota.enforce_repo_limit(
        request,
        customer_id,
        customer_repos.repo_id_for_url(str(repo_info["clone_url"])),
        tier=user.tier,
    )
    repo = customer_repos.ingest_repo(
        git_url=repo_info["clone_url"],
        customer_id=customer_id,
        workspace_root=settings.customer_workspace_root,
        max_repo_bytes=settings.ingest_max_repo_bytes,
        clone_timeout_seconds=settings.ingest_clone_timeout_seconds,
        auth_env=customer_repos.github_auth_env(connection.access_token),
        source="github",
    )
    store = customer_repos.get_customer_store(request)
    store.setdefault(customer_id, {})[repo.repo_id] = repo
    quota.get_store(request).save_repo(
        persistence.record_for_repo(
            customer_id, repo.repo_id, repo.git_url, repo.index, repo.size_bytes, source="github"
        )
    )
    log.info(
        "github_repo_ingested",
        user_id=user.id,
        repo_id=repo.repo_id,
        private=repo_info["private"],
    )
    return GitHubIngestResponse(
        repo_id=repo.repo_id,
        git_url=repo.git_url,
        files_indexed=repo.index.stats.files_indexed,
        chunks=repo.index.stats.chunks,
        size_bytes=repo.size_bytes,
        private=bool(repo_info["private"]),
    )


__all__ = ["router"]
