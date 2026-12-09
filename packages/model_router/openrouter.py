"""OpenRouter adapter — the first first-class provider adapter (MMIS-003).

OpenRouter is an aggregator: one key and one OpenAI-compatible endpoint
reach models from all four approved providers (OpenAI, Anthropic, Google,
xAI) by slug. Samuel's hybrid decision (2026-12-09) makes it adapter #1
behind the gateway; direct per-provider adapters are separate, later
tickets, each gated on his key/spend approval.

Design points:

* The model slug is passed to the endpoint **verbatim** — it is the
  provider-prefixed catalogue identifier, and rewriting it would break
  the aggregator's routing.
* Every registered slug gets its own backend instance, so several models
  are selectable through the one adapter (the pre-MMIS code had exactly
  one external slot). The router registration name for a slug is the
  slug itself; the operative registry (MT2) maps ``(provider, model_id)``
  rows onto these names.
* Results are stamped ``provider="openrouter"`` and ``model_id`` = the
  model the endpoint reports as having served the request, which is the
  traceability record MT3 exists to produce.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

import httpx

from .backends import OpenAICompatibleBackend
from .base import BackendKind
from .router import ModelRouter

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_PROVIDER = "openrouter"


class OpenRouterBackend(OpenAICompatibleBackend):
    """One configured OpenRouter model slug behind the gateway contract."""

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
        base_url: str = OPENROUTER_BASE_URL,
    ) -> None:
        super().__init__(
            base_url,
            model,
            api_key=api_key,
            timeout=timeout,
            client=client,
            provider=OPENROUTER_PROVIDER,
        )


def openrouter_backend(
    model_slug: str,
    *,
    api_key: str | None = None,
    timeout: float = 30.0,
    client: httpx.Client | None = None,
) -> OpenRouterBackend:
    """Build the adapter instance for one slug."""
    return OpenRouterBackend(model_slug, api_key=api_key, timeout=timeout, client=client)


def register_openrouter_models(
    router: ModelRouter,
    model_slugs: Iterable[str],
    *,
    api_key: str | None = None,
    timeout: float = 30.0,
    client_factory: Callable[[str], httpx.Client | None] | None = None,
) -> list[str]:
    """Register one backend per slug on ``router``; returns the registration names.

    ``client_factory`` exists so tests (and future per-model transport
    tuning) can supply a transport per slug; production passes ``None``
    and each backend builds its own client with the shared timeout.
    """
    names: list[str] = []
    for slug in model_slugs:
        client = client_factory(slug) if client_factory is not None else None
        router.register(
            slug,
            OpenRouterBackend(slug, api_key=api_key, timeout=timeout, client=client),
            kind=BackendKind.EXTERNAL,
        )
        names.append(slug)
    return names
