"""Coding agent endpoint — ``POST /v1/agent/run``.

Runs the AetherMind Agent (apps.api.core.agent) against one of the
caller's own ingested repositories: plan → retrieve → propose unified
-diff patches → self-review. By default the agent **never writes** to
the customer's repository and never commits — it returns patch
proposals for human review. The one exception is the per-run opt-in
``push_to_github`` (default false): for a repository that was
ingested through the customer's own GitHub Connect connection, the
final validated patches are committed to a NEW branch and a pull
request is opened via apps.api.core.github_push — never a direct
push to the default branch, never a merge. A failed or ineligible
push is reported in the run result (``push``) and never fails the
run. The optional build step runs the repo's own build/test commands
only inside the configured sandbox (apps.api.core.sandbox); it fails
closed when the sandbox is unavailable.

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

import uuid
from datetime import UTC, datetime
from urllib.parse import urlsplit

import structlog
from fastapi import APIRouter, HTTPException, Request, Response
from packages.model_router import (
    GenerationRequest,
    NoBackendAvailableError,
    UnknownBackendError,
)
from pydantic import BaseModel, Field

from apps.api.core import agent as agent_core
from apps.api.core import (
    auth,
    build_runner,
    customer_repos,
    github_push,
    persistence,
    quota,
    sandbox,
)
from apps.api.core.config import settings
from apps.api.core.routing import build_router, planning_pin
from apps.api.core.security import hash_api_key
from apps.api.routes import task_common as tc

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
    push_to_github: bool = Field(
        False,
        description=(
            "Opt-in per run (default off): after the run, commit the final "
            "patches to a NEW branch on GitHub and open a pull request. Only "
            "available for repositories ingested through GitHub Connect; "
            "never pushes to the default branch and never merges."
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
    # MT3 traceability (additive): the provider/model that actually
    # served the run's completions, from the gateway's structured
    # results. None when no completion reported an identity.
    model_provider: str | None = None
    model_id: str | None = None


class AgentBuildResponse(BaseModel):
    status: str  # passed | failed | not_detected | not_run | sandbox_unavailable
    stack: str | None = None
    log_tail: str = ""
    fix_attempted: bool = False
    sandbox: str | None = None  # provider that ran the build (local | service | e2b)
    isolation: str | None = None  # honest description of the sandbox boundary used


class AgentPushResponse(BaseModel):
    # not_requested | created | failed | not_eligible | no_patch
    status: str
    branch: str | None = None
    pr_url: str | None = None
    pr_number: int | None = None
    reason: str = ""


class AgentRunResponse(BaseModel):
    run_id: str
    repo_id: str
    task: str
    plan: list[PlanStepResponse]
    patches: list[PatchResponse]
    review_notes: str
    notes: list[str]
    usage: AgentUsageResponse
    build: AgentBuildResponse
    push: AgentPushResponse


def _full_name_for(git_url: str) -> str | None:
    """owner/repo for a github.com clone URL, else None."""
    parts = urlsplit(git_url)
    if (parts.hostname or "").lower() != "github.com":
        return None
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) != 2:
        return None
    owner, repo = segments
    if repo.endswith(".git"):
        repo = repo[:-4]
    return f"{owner}/{repo}"


def _pr_title(task: str) -> str:
    first_line = task.strip().splitlines()[0] if task.strip() else "Agent changes"
    return f"[AetherMind Agent] {first_line}"[:100]


def _pr_body(
    *,
    task: str,
    result: agent_core.AgentResult,
    run_id: str,
) -> str:
    """PR description built from the run's own records — honest by construction.

    The build section states the actual build outcome (including
    failure and its log tail) and the sandbox that ran it; nothing
    here claims tests passed unless the build status says so.
    """
    lines = [
        "Opened by the **AetherMind coding agent** from an opt-in dashboard run "
        f"(`run {run_id}`). Review the changes before merging — the agent never "
        "merges its own pull requests.",
        "",
        "## Task",
        task.strip(),
        "",
        "## Plan",
    ]
    lines += [f"{i}. {step.title}" for i, step in enumerate(result.plan, start=1)] or [
        "_(no plan steps recorded)_"
    ]
    lines += ["", "## Changes"]
    if result.patches:
        for patch in result.patches:
            lines.append(f"- `{patch.file}` — {patch.explanation}")
    else:
        lines.append("_(no patches)_")
    lines += ["", "## Self-review", result.review_notes or "_(no review notes)_"]
    lines += ["", "## Build"]
    if result.build_status == "passed":
        lines.append(f"Build **passed** (stack: {result.build_stack or 'unknown'}).")
    elif result.build_status == "failed":
        lines.append(
            "Build **failed** — the patches are proposed anyway; the failure is "
            "recorded here, not hidden."
        )
        if result.build_stack:
            lines.append(f"Stack: {result.build_stack}.")
        if result.build_log_tail:
            lines += ["", "```", result.build_log_tail[-1500:], "```"]
    elif result.build_status == "not_run":
        lines.append("Build was not run for this change.")
    elif result.build_status == "sandbox_unavailable":
        lines.append("Build could not run: the build sandbox was unavailable.")
    else:
        lines.append(f"Build status: {result.build_status} (no build system detected).")
    if result.build_sandbox:
        lines.append(f"Build sandbox: {result.build_sandbox}.")
    if result.build_isolation:
        lines.append(f"Isolation: {result.build_isolation}")
    if result.build_fix_attempted:
        lines.append("One build-fix round was attempted during the run.")
    if result.notes:
        lines += ["", "## Run notes"] + [f"- {note}" for note in result.notes]
    return "\n".join(lines)


def _maybe_push(
    request: Request,
    *,
    repo: customer_repos.IngestedRepo,
    result: agent_core.AgentResult,
    task: str,
    run_id: str,
    customer_id: str,
) -> AgentPushResponse:
    """The opt-in push-back. Never raises: every outcome is a status.

    Eligibility rails, in order: the repo must have entered the
    caller's bucket through GitHub Connect (``source == "github"``);
    the caller must be a customer-account API key (env-configured keys
    have no GitHub connection); that account must currently be
    connected; and the run must have produced a valid patch set.
    """
    if repo.source != "github":
        return AgentPushResponse(
            status="not_eligible",
            reason=(
                "Push-back is only available for repositories ingested through "
                "GitHub Connect. This repository was ingested from a public URL."
            ),
        )
    full_name = _full_name_for(repo.git_url)
    if full_name is None:
        return AgentPushResponse(
            status="not_eligible",
            reason="This repository's URL is not a github.com repository.",
        )
    presented = request.headers.get("X-API-Key")
    user_store = auth.get_user_store(request)
    key_record = user_store.get_user_key_by_hash(hash_api_key(presented)) if presented else None
    if key_record is None or key_record.revoked:
        return AgentPushResponse(
            status="not_eligible",
            reason=(
                "Push-back needs one of your account API keys: the key used for "
                "this run is not linked to a customer account with GitHub connected."
            ),
        )
    connection = user_store.get_github_connection(key_record.user_id)
    if connection is None:
        return AgentPushResponse(
            status="not_eligible",
            reason="GitHub is not connected for this account. Connect GitHub in the dashboard first.",
        )
    if not result.patches:
        return AgentPushResponse(
            status="no_patch",
            reason="The run produced no valid patch, so there was nothing to push.",
        )
    changed = agent_core.changed_file_contents(repo.index, result.patches)
    if changed is None:
        return AgentPushResponse(
            status="no_patch",
            reason="The run's patch set did not apply cleanly, so there was nothing to push.",
        )
    if not changed:
        return AgentPushResponse(
            status="no_patch",
            reason="The run's patches did not produce any file changes to push.",
        )

    outcome = github_push.push_pull_request(
        connection.access_token,
        full_name=full_name,
        files=changed,
        branch_base=f"aethermind/agent-{run_id}",
        title=_pr_title(task),
        body=_pr_body(task=task, result=result, run_id=run_id),
    )
    push = AgentPushResponse(
        status=outcome.status,
        branch=outcome.branch,
        pr_url=outcome.pr_url,
        pr_number=outcome.pr_number,
        reason=outcome.reason,
    )
    # Audit: structured log + durable record (user, repo, branch, PR
    # URL, outcome). The access token appears in neither.
    log.info(
        "agent_github_push",
        user_id=key_record.user_id,
        repo=full_name,
        branch=outcome.branch,
        pr_url=outcome.pr_url,
        status=outcome.status,
    )
    quota.get_store(request).save_agent_push(
        persistence.AgentPushRecord(
            id=uuid.uuid4().hex,
            user_id=key_record.user_id,
            customer_id=customer_id,
            repo_id=repo.repo_id,
            repo_full_name=full_name,
            branch=outcome.branch or "",
            pr_url=outcome.pr_url,
            status=outcome.status,
            reason=outcome.reason,
            created_at=datetime.now(UTC).isoformat(),
        )
    )
    return push


@router.post("/run", response_model=AgentRunResponse)
def run(request: Request, response: Response, body: AgentRunRequest) -> AgentRunResponse:
    if not settings.agent_enabled:
        raise HTTPException(status_code=503, detail="The coding agent is disabled.")

    customer_id = customer_repos.customer_id_for_request(request)
    # Hardening item 6: rebuild a restart-lost snapshot on first touch.
    try:
        ensured = tc.ensure_repo_for_key(
            request, customer_id=customer_id, repo_id=body.repo_id
        )
    except customer_repos.SnapshotUnavailable as exc:
        raise HTTPException(
            status_code=503, detail=f"snapshot_unavailable: {exc.detail}"
        ) from exc
    if ensured is None:
        raise HTTPException(status_code=404, detail="Repository not found for this API key.")
    repo, _rebuilt = ensured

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

    task_store = getattr(request.app.state, "task_store", None)
    model_router = build_router(request.app, settings, store=task_store)
    pin = planning_pin(request.app, model_router)
    serving: dict[str, str | None] = {"provider": None, "model_id": None}

    def llm(prompt: str) -> str:
        try:
            result = model_router.generate_request(
                GenerationRequest.from_prompt(
                    prompt,
                    max_new_tokens=settings.agent_max_new_tokens,
                    temperature=0.2,
                    top_k=None,
                ),
                model=pin,
            )
        except (NoBackendAvailableError, UnknownBackendError) as exc:
            # Upstream error text can contain internal URLs: log the
            # failure names server-side, surface only a generic error.
            log.warning("agent_llm_failed", failures=getattr(exc, "failures", None))
            raise agent_core.AgentLLMError("model provider unavailable") from exc
        # Traceability (MT3): remember what actually served, for the
        # run's usage record — the last call's identity is the run's.
        if result.provider:
            serving["provider"] = result.provider
        if result.model_id:
            serving["model_id"] = result.model_id
        return result.completion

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

    run_id = uuid.uuid4().hex[:8]
    if body.push_to_github:
        push = _maybe_push(
            request,
            repo=repo,
            result=result,
            task=body.task,
            run_id=run_id,
            customer_id=customer_id,
        )
    else:
        push = AgentPushResponse(status="not_requested")

    response.headers.update(quota.quota_headers(request))
    return AgentRunResponse(
        run_id=run_id,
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
            model_provider=serving["provider"],
            model_id=serving["model_id"],
        ),
        build=AgentBuildResponse(
            status=result.build_status,
            stack=result.build_stack,
            log_tail=result.build_log_tail,
            fix_attempted=result.build_fix_attempted,
            sandbox=result.build_sandbox,
            isolation=result.build_isolation,
        ),
        push=push,
    )


__all__ = ["router"]
