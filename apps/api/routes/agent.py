"""Coding agent endpoint — ``POST /v1/agent/run``.

Runs the AetherMind Agent (apps.api.core.agent) against one of the
caller's own ingested repositories: plan → retrieve → propose unified
-diff patches → self-review. The agent **never writes** to the
customer's repository and never commits — it returns patch proposals
for human review. The optional build step runs the repo's own
build/test commands only inside the configured sandbox
(apps.api.core.sandbox); it fails closed when the sandbox is
unavailable.

Isolation: the repo lookup goes through the same per-customer store as
search, keyed by the caller's API-key identity, so an unknown *or
foreign* ``repo_id`` is a plain 404 — a customer can only ever agent
against their own repos.

Quota: every successful LLM call the run makes is charged 1:1 against
the caller's monthly **generation** quota via the existing
``api_usage`` accounting (the same counter ``/v1/generate`` uses), and
the run's call cap is additionally clamped to the caller's remaining
generation allowance. Internal BM25 retrievals are not billed as
searches. See docs/agent.md.
"""

from __future__ import annotations

import structlog
from fastapi import APIRouter, HTTPException, Request, Response
from packages.model_router import NoBackendAvailableError, UnknownBackendError
from pydantic import BaseModel, Field

from apps.api.core import agent as agent_core
from apps.api.core import build_runner, customer_repos, quota, sandbox
from apps.api.core.config import settings
from apps.api.core.routing import EXTERNAL_NAME, build_router

router = APIRouter(prefix="/v1/agent", tags=["agent"])
log = structlog.get_logger(__name__)


class AgentRunRequest(BaseModel):
    repo_id: str = Field(..., min_length=1, max_length=64)
    task: str = Field(..., min_length=3, max_length=2000)
    max_steps: int | None = Field(
        None,
        ge=1,
        le=10,
        description="Plan steps to attempt; capped by the server's hard limit.",
    )
    build: bool = Field(
        True,
        description=(
            "Run the build step: apply the patches to an isolated copy of the "
            "repo and run its build/tests (never the customer's live repo)."
        ),
    )


class PlanStepResponse(BaseModel):
    title: str
    query: str
    file: str | None = None


class PatchResponse(BaseModel):
    file: str
    diff: str
    explanation: str


class AgentUsageResponse(BaseModel):
    llm_calls: int
    searches: int
    steps_completed: int
    generations_charged: int


class AgentBuildResponse(BaseModel):
    status: str  # passed | failed | not_detected | not_run | sandbox_unavailable
    stack: str | None = None
    log_tail: str = ""
    fix_attempted: bool = False
    sandbox: str | None = None  # provider that ran the build (local | service | e2b)
    isolation: str | None = None  # honest description of the sandbox boundary used


class AgentRunResponse(BaseModel):
    repo_id: str
    task: str
    plan: list[PlanStepResponse]
    patches: list[PatchResponse]
    review_notes: str
    notes: list[str]
    usage: AgentUsageResponse
    build: AgentBuildResponse


@router.post("/run", response_model=AgentRunResponse)
def run(request: Request, response: Response, body: AgentRunRequest) -> AgentRunResponse:
    if not settings.agent_enabled:
        raise HTTPException(status_code=503, detail="The coding agent is disabled.")

    customer_id = customer_repos.customer_id_for_request(request)
    store = customer_repos.get_customer_store(request)
    repo = store.get(customer_id, {}).get(body.repo_id)
    if repo is None:
        raise HTTPException(status_code=404, detail="Repository not found for this API key.")

    if getattr(request.app.state, "external_backend", None) is None:
        raise HTTPException(
            status_code=503,
            detail=(
                "The agent needs the external model provider, which is not "
                "configured on this deployment."
            ),
        )

    # The run spends generation quota, so it must fit the same monthly
    # allowance as /v1/generate — checked up front (429 when exhausted)
    # and clamped so a run can never push the caller over their limit.
    status = quota.check_quota(request, "generation")
    max_llm_calls = settings.agent_max_llm_calls
    if settings.quota_enabled and status.generations_limit is not None:
        remaining = status.generations_limit - status.generations_used
        max_llm_calls = min(max_llm_calls, remaining)

    model_router = build_router(request.app, settings)

    def llm(prompt: str) -> str:
        try:
            result = model_router.generate(
                prompt,
                model=EXTERNAL_NAME,
                max_new_tokens=settings.agent_max_new_tokens,
                temperature=0.2,
                top_k=None,
            )
        except (NoBackendAvailableError, UnknownBackendError) as exc:
            # Upstream error text can contain internal URLs: log the
            # failure names server-side, surface only a generic error.
            log.warning("agent_llm_failed", failures=getattr(exc, "failures", None))
            raise agent_core.AgentLLMError("model provider unavailable") from exc
        return str(result["completion"])

    max_steps = min(
        body.max_steps or settings.agent_max_steps_default,
        settings.agent_max_steps_cap,
    )
    build_fn = None
    if body.build and settings.agent_build_enabled:
        # Customer code runs ONLY inside the configured sandbox
        # provider; run_build fails closed (sandbox_unavailable, no
        # execution) when the provider cannot run — see
        # docs/sandboxed-builds.md (audit finding C-1).
        build_provider = sandbox.provider_from_settings(settings)
        build_fn = lambda files: build_runner.run_build(  # noqa: E731
            files,
            build_timeout_seconds=settings.agent_build_timeout_seconds,
            install_timeout_seconds=settings.agent_build_install_timeout_seconds,
            provider=build_provider,
        )
    try:
        result = agent_core.run_agent(
            index=repo.index,
            task=body.task,
            llm=llm,
            max_steps=max_steps,
            max_llm_calls=max_llm_calls,
            chunks_per_step=settings.agent_chunks_per_step,
            # 1 successful LLM call == 1 generation charged, exactly
            # like a /v1/generate call (record_usage no-ops when quota
            # enforcement is disabled, mirroring the generate route).
            on_llm_call=lambda: quota.record_usage(request, "generation"),
            build_fn=build_fn,
        )
    except agent_core.AgentProviderError as exc:
        log.warning("agent_run_failed", repo_id=body.repo_id, error=str(exc))
        raise HTTPException(
            status_code=502,
            detail="The model provider failed during the agent run. Please try again later.",
        ) from exc
    log.info(
        "agent_run_completed",
        repo_id=body.repo_id,
        llm_calls=result.llm_calls,
        patches=len(result.patches),
        build_status=result.build_status,
        build_stack=result.build_stack,
    )

    response.headers.update(quota.quota_headers(request))
    return AgentRunResponse(
        repo_id=body.repo_id,
        task=body.task,
        plan=[
            PlanStepResponse(title=step.title, query=step.query, file=step.file)
            for step in result.plan
        ],
        patches=[
            PatchResponse(file=patch.file, diff=patch.diff, explanation=patch.explanation)
            for patch in result.patches
        ],
        review_notes=result.review_notes,
        notes=result.notes,
        usage=AgentUsageResponse(
            llm_calls=result.llm_calls,
            searches=result.searches,
            steps_completed=result.steps_completed,
            generations_charged=result.llm_calls,
        ),
        build=AgentBuildResponse(
            status=result.build_status,
            stack=result.build_stack,
            log_tail=result.build_log_tail,
            fix_attempted=result.build_fix_attempted,
            sandbox=result.build_sandbox,
            isolation=result.build_isolation,
        ),
    )


__all__ = ["router"]
