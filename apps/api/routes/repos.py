"""Customer repository ingestion endpoints (market-sale MVP).

``POST /v1/repos/ingest`` clones a public https git URL into the
caller's isolated workspace and indexes it; ``GET /v1/repos`` lists the
repositories the caller's key has ingested. Searching an ingested
repository happens through the existing search route:
``GET /v1/search?q=...&repo_id=...``. See
``apps.api.core.customer_repos`` for the SSRF/size/time protections and
the documented remaining risks.
"""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from apps.api.core import customer_repos, persistence, quota
from apps.api.core.config import settings

router = APIRouter(prefix="/v1/repos", tags=["repos"])
log = structlog.get_logger(__name__)


class IngestRequest(BaseModel):
    git_url: str = Field(..., min_length=1, max_length=2048)


class RepoSummary(BaseModel):
    repo_id: str
    git_url: str
    files_indexed: int
    chunks: int
    size_bytes: int
    # "github" repos (Connect-GitHub ingest) are eligible for the
    # agent's opt-in push-back PR flow; "public" ones are not.
    source: str = "public"


class IngestResponse(RepoSummary):
    pass


class RepoListResponse(BaseModel):
    repos: list[RepoSummary]


def _summary(repo: customer_repos.IngestedRepo) -> IngestResponse:
    # IngestResponse is a RepoSummary subclass with no extra fields;
    # returning the subclass satisfies both the ingest endpoint's
    # declared response type and the list endpoint's item type.
    return IngestResponse(
        repo_id=repo.repo_id,
        git_url=repo.git_url,
        files_indexed=repo.index.stats.files_indexed,
        chunks=repo.index.stats.chunks,
        size_bytes=repo.size_bytes,
        source=repo.source,
    )


@router.post("/ingest", response_model=IngestResponse)
def ingest(request: Request, body: IngestRequest) -> IngestResponse:
    customer_id = customer_repos.customer_id_for_request(request)
    # Per-tier repo cap (pricing promise, audit H-2): refuse a *new*
    # repo beyond the caller's tier limit before any clone work runs.
    quota.enforce_repo_limit(
        request, customer_id, customer_repos.repo_id_for_url(body.git_url.strip())
    )
    repo = customer_repos.ingest_repo(
        git_url=body.git_url,
        customer_id=customer_id,
        workspace_root=settings.customer_workspace_root,
        max_repo_bytes=settings.ingest_max_repo_bytes,
        clone_timeout_seconds=settings.ingest_clone_timeout_seconds,
    )
    store = customer_repos.get_customer_store(request)
    store.setdefault(customer_id, {})[repo.repo_id] = repo
    # Persist registry + index so the repo survives a service restart
    # (best-effort: a store failure is logged, never fails the ingest).
    quota.get_store(request).save_repo(
        persistence.record_for_repo(
            customer_id, repo.repo_id, repo.git_url, repo.index, repo.size_bytes
        )
    )
    return _summary(repo)


@router.get("", response_model=RepoListResponse)
def list_repos(request: Request) -> RepoListResponse:
    customer_id = customer_repos.customer_id_for_request(request)
    store = customer_repos.get_customer_store(request)
    return RepoListResponse(repos=[_summary(r) for r in store.get(customer_id, {}).values()])


__all__ = ["router"]
