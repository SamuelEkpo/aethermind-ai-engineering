"""Groq adapter — the second direct provider adapter (MMIS-003).

Samuel's instruction (2026-12-09): "implement the available free
ones". Groq's free plan is a genuine $0 tier — no card required, real
API access within per-model rate limits — so, like Gemini, this
adapter activates on a key alone, with no spend decision.

Wire format: GroqCloud serves an OpenAI-compatible chat-completions
endpoint (``POST {base}/chat/completions``, ``Bearer`` key), so the
adapter is the generic :class:`OpenAICompatibleBackend` parameterised
with Groq's base URL and the provider stamp ``"groq"`` — the same
shape as the OpenRouter adapter, and deliberately NOT the generic
backend pointed at Groq by env: results must record the true serving
provider, never an aggregator's or nobody's name (the mislabelling
bug class MT3 fixed).

Free-plan models (verified against Groq's published documentation —
console.groq.com/docs/models and the free-plan rate-limit table — on
2026-12-09):

* ``openai/gpt-oss-120b`` and ``openai/gpt-oss-20b`` (Production
  models) and ``qwen/qwen3.8-27b`` (Preview): 131,072-token context
  windows; free plan limits of 30 requests/minute, 1,000
  requests/day and 200,000 tokens/day per model; $0 on the free plan.
* The Llama chat models are NOT registered: Groq removed
  ``llama-3.3-70b-versatile`` and ``llama-3.1-8b-instant`` from the
  free plan in August 2026.

Capability honesty follows the wire: the chat-completions format
carries tool definitions and a response_format through verbatim, so
tool calling and structured output are advertised (Groq documents
tool use for all three registered models, and structured outputs for
the gpt-oss pair); streaming is defined in the gateway contract but
not implemented by this adapter, so it stays ``False``; the gateway
``Message`` carries text only, so vision stays ``False`` even for
the multimodal Qwen model.

Free-tier discipline matches the Gemini adapter: a 429 is a normal
operating condition on a rate-limited free plan — it surfaces as
:class:`RateLimitedError` through the shared taxonomy and the
router's fallback moves the request to the next eligible backend
(Gemini, OpenRouter, …) instead of retrying in a storm.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

import httpx

from .backends import OpenAICompatibleBackend
from .base import BackendKind
from .router import ModelRouter

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_PROVIDER = "groq"

# The free-plan chat models, verified against Groq's documentation on
# 2026-12-09 (see module docstring). Registration order is the
# built-in preference order when the catalogue predates the rows.
GROQ_FREE_PLAN_MODELS: tuple[str, ...] = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
)


class GroqBackend(OpenAICompatibleBackend):
    """One configured Groq model behind the gateway contract."""

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
        base_url: str = GROQ_BASE_URL,
    ) -> None:
        super().__init__(
            base_url,
            model,
            api_key=api_key,
            timeout=timeout,
            client=client,
            provider=GROQ_PROVIDER,
        )


def groq_backend(
    model: str,
    *,
    api_key: str | None = None,
    timeout: float = 30.0,
    client: httpx.Client | None = None,
) -> GroqBackend:
    """Build the adapter instance for one Groq model."""
    return GroqBackend(model, api_key=api_key, timeout=timeout, client=client)


def register_groq_models(
    router: ModelRouter,
    model_ids: Iterable[str],
    *,
    api_key: str | None = None,
    timeout: float = 30.0,
    client_factory: Callable[[str], httpx.Client | None] | None = None,
) -> list[str]:
    """Register one backend per model id on ``router``; returns the names.

    The registration name for a model is its model id, mirroring the
    OpenRouter and Gemini adapters, so a registry ``(groq, model_id)``
    row maps onto exactly one router name.
    """
    names: list[str] = []
    for model_id in model_ids:
        client = client_factory(model_id) if client_factory is not None else None
        router.register(
            model_id,
            GroqBackend(model_id, api_key=api_key, timeout=timeout, client=client),
            kind=BackendKind.EXTERNAL,
        )
        names.append(model_id)
    return names
