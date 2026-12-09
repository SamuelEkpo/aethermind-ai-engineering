"""Public "Ask Aether" assistant endpoint for the landing page.

The landing-page widget used to answer from a canned client-side
knowledge base: it could not be updated without a site deploy, and it
had drifted from the product (it described the pre-Phase-1 agent and
knew nothing about approvals, checkpoints, architecture intelligence
or the model gateway). This endpoint makes the assistant genuinely
live: every question is answered by the platform's own model gateway,
grounded in the curated product knowledge in
``apps.api.core.assistant_knowledge``.

Public by design (it serves anonymous landing-page visitors), so it
is exempt from API-key auth — narrowly, this exact path only (see
apps.api.core.security) — and defends itself instead:
- a per-IP sliding-window limit and a global daily cap, because the
  free-tier model pool is shared with the whole product;
- a hard question-length cap and a capped completion size;
- no quota identity, no customer data, nothing but the curated
  knowledge text ever reaches the model.
"""

from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque
from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, HTTPException, Request
from packages.model_router import NoBackendAvailableError, UnknownBackendError
from pydantic import BaseModel, Field

from apps.api.core.assistant_knowledge import build_assistant_prompt
from apps.api.core.config import settings
from apps.api.core.routing import EXTERNAL_NAME, build_router

router = APIRouter(prefix="/v1/assistant", tags=["assistant"])
log = structlog.get_logger(__name__)

# Abuse / cost guards. The model pool behind this endpoint is the
# product's free tier (~50 requests/day account-wide on OpenRouter),
# shared with paying-surface work — the caps keep the landing widget
# from starving it while staying generous for genuine visitors.
_PER_IP_LIMIT = 12
_PER_IP_WINDOW_SECONDS = 600.0
_GLOBAL_DAILY_LIMIT = 120


class _AssistantLimiter:
    """In-memory per-IP sliding window + global daily counter.

    Same single-instance caveat as the platform rate limiter
    (apps.api.core.security): limits are per process and reset on
    restart; Redis is the upgrade path if the API ever scales out.
    """

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._day = ""
        self._day_count = 0

    def check(self, identity: str) -> int:
        """Record one attempt; return retry-after seconds if limited."""
        now = time.monotonic()
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        with self._lock:
            if today != self._day:
                self._day, self._day_count = today, 0
            if self._day_count >= _GLOBAL_DAILY_LIMIT:
                return 3600
            bucket = self._hits[identity]
            cutoff = now - _PER_IP_WINDOW_SECONDS
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= _PER_IP_LIMIT:
                return max(1, math.ceil(bucket[0] + _PER_IP_WINDOW_SECONDS - now))
            bucket.append(now)
            self._day_count += 1
            return 0


_limiter = _AssistantLimiter()


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=600)


class AskResponse(BaseModel):
    answer: str
    model: str
    provider: str | None = None


@router.post("/ask", response_model=AskResponse)
def ask(body: AskRequest, request: Request) -> AskResponse:
    client = request.client
    identity = f"ip:{client.host if client else 'unknown'}"
    retry_after = _limiter.check(identity)
    if retry_after:
        raise HTTPException(
            status_code=429,
            detail="The assistant has had a lot of questions — please try again shortly.",
            headers={"Retry-After": str(retry_after)},
        )

    app = request.app
    store = getattr(app.state, "task_store", None)
    model_router = build_router(app, settings, store=store)
    if EXTERNAL_NAME not in model_router.names:
        raise HTTPException(
            status_code=503,
            detail="The assistant is unavailable right now — its model is not configured.",
        )

    prompt = build_assistant_prompt(body.question)
    try:
        result = model_router.generate(
            prompt,
            model=EXTERNAL_NAME,
            max_new_tokens=420,
            temperature=0.3,
            top_k=40,
        )
    except (UnknownBackendError, NoBackendAvailableError) as exc:
        # Upstream text can contain internal URLs: log it, expose none.
        log.warning("assistant_generation_failed", error=repr(exc))
        raise HTTPException(
            status_code=502,
            detail="The assistant's model is temporarily unavailable — please try again in a moment.",
        ) from exc

    answer = str(result.get("completion") or result.get("text") or "").strip()
    if answer.startswith(prompt.strip()):
        answer = answer[len(prompt.strip()) :].strip()
    if not answer:
        raise HTTPException(
            status_code=502,
            detail="The assistant returned an empty answer — please try again.",
        )
    log.info(
        "assistant_answered",
        question_chars=len(body.question),
        answer_chars=len(answer),
        model=str(result.get("model") or EXTERNAL_NAME),
        provider=result.get("provider"),
    )
    return AskResponse(
        answer=answer,
        model=str(result.get("model_id") or result.get("model") or EXTERNAL_NAME),
        provider=result.get("provider"),
    )
