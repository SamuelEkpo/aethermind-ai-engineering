"""
Code search endpoint (Phase 7 remainder).

Exposes the already-built BM25 repository index (packages.code_intelligence
RepoIndex) over HTTP. The index is built lazily on the first request from
``settings.code_index_root`` and cached on ``app.state`` for the life of the
process. Files containing detected secrets are never indexed (RepoIndex
guarantees this), so search results cannot leak them into a response.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, cast

import structlog
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel

from apps.api.core import customer_repos, quota
from apps.api.core.config import settings
from apps.api.routes import task_common as tc

if TYPE_CHECKING:
    from packages.code_intelligence import RepoIndex

router = APIRouter(prefix="/v1", tags=["search"])
log = structlog.get_logger(__name__)


class SearchHitResponse(BaseModel):
    path: str
    start_line: int
    end_line: int
    score: float
    text: str


class SearchResponse(BaseModel):
    query: str
    root: str
    files_indexed: int
    chunks: int
    hits: list[SearchHitResponse]


def _get_index(request: Request) -> RepoIndex:
    index = getattr(request.app.state, "code_index", None)
    if index is not None:
        return cast("RepoIndex", index)

    from packages.code_intelligence import RepoIndex

    root = Path(settings.code_index_root)
    if not root.is_dir():
        raise HTTPException(
            status_code=503,
            detail=f"Code index root is not a directory: {root}",
        )
    index = RepoIndex.build(root)
    request.app.state.code_index = index
    log.info(
        "code_index_built",
        root=str(root),
        files_indexed=index.stats.files_indexed,
        chunks=index.stats.chunks,
    )
    return index


@router.get("/search", response_model=SearchResponse)
def search(
    request: Request,
    response: Response,
    q: str = Query(..., min_length=1, max_length=500),
    k: int = Query(5, ge=1, le=20),
    repo_id: str | None = Query(None, max_length=64),
) -> SearchResponse:
    quota.check_quota(request, "search")
    if repo_id is not None:
        # Per-customer ingested repository: the store is keyed by the
        # caller's API-key id first, so a customer can never reach another
        # customer's index — an unknown or foreign repo_id is a plain 404.
        customer_id = customer_repos.customer_id_for_request(request)
        # Hardening item 6: a snapshot lost to a restart is rebuilt
        # transparently from its persisted registry record on first
        # touch; only a repo with no persisted source at all 404s.
        try:
            ensured = tc.ensure_repo_for_key(
                request, customer_id=customer_id, repo_id=repo_id
            )
        except customer_repos.SnapshotUnavailable as exc:
            raise HTTPException(
                status_code=503, detail=f"snapshot_unavailable: {exc.detail}"
            ) from exc
        if ensured is None:
            raise HTTPException(status_code=404, detail="Repository not found for this API key.")
        repo, _rebuilt = ensured
        hits = repo.index.search(q, k=k)
        quota.record_usage(request, "search")
        response.headers.update(quota.quota_headers(request))
        return SearchResponse(
            query=q,
            root=f"customer-repo:{repo_id}",
            files_indexed=repo.index.stats.files_indexed,
            chunks=repo.index.stats.chunks,
            hits=[
                SearchHitResponse(
                    path=hit.chunk.path,
                    start_line=hit.chunk.start_line,
                    end_line=hit.chunk.end_line,
                    score=hit.score,
                    text=hit.chunk.text,
                )
                for hit in hits
            ],
        )
    index = _get_index(request)
    hits = index.search(q, k=k)
    quota.record_usage(request, "search")
    response.headers.update(quota.quota_headers(request))
    return SearchResponse(
        query=q,
        root=settings.code_index_root,
        files_indexed=index.stats.files_indexed,
        chunks=index.stats.chunks,
        hits=[
            SearchHitResponse(
                path=hit.chunk.path,
                start_line=hit.chunk.start_line,
                end_line=hit.chunk.end_line,
                score=hit.score,
                text=hit.chunk.text,
            )
            for hit in hits
        ],
    )
