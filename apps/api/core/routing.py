"""Build a ModelRouter from the application's current state and settings."""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import FastAPI
from packages.model_router import (
    GEMINI_FREE_TIER_MODELS,
    GROQ_FREE_PLAN_MODELS,
    OPENROUTER_BASE_URL,
    BackendKind,
    GeminiBackend,
    GroqBackend,
    LocalBackend,
    ModelRouter,
    OpenAICompatibleBackend,
    OpenRouterBackend,
    RoutingPolicy,
)

from apps.api.core import model_registry
from apps.api.core.config import Settings

log = structlog.get_logger(__name__)

LOCAL_NAME = "aethermind"
EXTERNAL_NAME = "external"


def build_external_backend(settings: Settings) -> OpenAICompatibleBackend | None:
    """Create the optional external backend, or None when it is not configured.

    When the configured endpoint is OpenRouter's, the backend is the
    first-class OpenRouter adapter (MT3) so results are stamped with the
    true provider; any other OpenAI-compatible endpoint keeps the
    generic backend with no provider claim.
    """
    if not settings.external_llm_base_url or not settings.external_llm_model:
        return None
    if settings.external_llm_base_url.rstrip("/") == OPENROUTER_BASE_URL:
        return OpenRouterBackend(
            settings.external_llm_model,
            api_key=settings.external_llm_api_key,
            timeout=settings.external_llm_timeout,
        )
    return OpenAICompatibleBackend(
        settings.external_llm_base_url,
        settings.external_llm_model,
        api_key=settings.external_llm_api_key,
        timeout=settings.external_llm_timeout,
    )


def _register_registry_models(
    router: ModelRouter, settings: Settings, store: Any, *, external: Any
) -> None:
    """Register the registry's eligible OpenRouter models (MT2/MT3).

    The registry is operative: only rows passing
    ``model_registry.is_eligible`` (status active AND enabled) are
    registered, so a disabled or unavailable model cannot be selected.
    Each OpenRouter slug becomes a backend named by the slug itself.
    Google rows are handled by ``_register_gemini_models`` (MT6) and
    Groq rows by ``_register_groq_models``; direct-provider rows for
    the remaining providers (openai/anthropic/xai) are skipped —
    their adapters are later tickets (MT4–MT6); an active row for one
    stays unselectable rather than being silently mis-served.

    Best-effort by design: a registry read failure degrades to the
    env-composed router (and is logged), never to a broken request.
    """
    try:
        rows = store.list_models()
    except Exception as exc:  # noqa: BLE001 - registry must not break routing
        log.warning("registry_read_failed", error=repr(exc))
        return
    _register_gemini_models(router, settings, rows)
    _register_groq_models(router, settings, rows)
    for row in rows:
        if not model_registry.is_eligible(row):
            continue
        if row.provider != "openrouter" or row.model_id in router.names:
            continue
        if external is not None and row.model_id == settings.external_llm_model:
            # The configured model is already built: alias the same
            # backend object under its slug name.
            router.register(row.model_id, external, kind=BackendKind.EXTERNAL)
        elif settings.external_llm_base_url and (
            settings.external_llm_base_url.rstrip("/") == OPENROUTER_BASE_URL
        ):
            # Additional slugs are only buildable when the configured
            # endpoint really is OpenRouter's — never stamp another
            # endpoint's traffic with the aggregator's provider name.
            router.register(
                row.model_id,
                OpenRouterBackend(
                    row.model_id,
                    api_key=settings.external_llm_api_key,
                    timeout=settings.external_llm_timeout,
                    base_url=settings.external_llm_base_url,
                ),
                kind=BackendKind.EXTERNAL,
            )


def _register_gemini_models(router: ModelRouter, settings: Settings, rows: Any) -> None:
    """Register the Gemini direct adapter's models (MT6) when keyed.

    The adapter exists only when ``GEMINI_API_KEY`` is configured —
    with no key, nothing is registered and the router is exactly the
    pre-MT6 composition (graceful degradation). Availability is
    resolved here in the registry layer, never by rewriting rows:
    catalogue rows for provider ``google`` are servable while keyed
    unless explicitly ``disabled`` (an operator veto), and the
    adapter's verified free-tier models are registered even when a
    deployment's catalogue predates them, subject to the same veto.
    """
    if not settings.gemini_api_key:
        return
    servable = {
        row.model_id
        for row in model_registry.direct_adapter_models(rows, "google", adapter_available=True)
    }
    vetoed = model_registry.disabled_model_ids(rows, "google")
    for model_id in dict.fromkeys([*servable, *GEMINI_FREE_TIER_MODELS]):
        if model_id in vetoed or model_id in router.names:
            continue
        router.register(
            model_id,
            GeminiBackend(
                model_id,
                api_key=settings.gemini_api_key,
                timeout=settings.external_llm_timeout,
            ),
            kind=BackendKind.EXTERNAL,
        )


def _register_groq_models(router: ModelRouter, settings: Settings, rows: Any) -> None:
    """Register the Groq adapter's models when keyed (MMIS-003).

    The same runtime resolution as the Gemini adapter: the adapter
    exists only when ``GROQ_API_KEY`` is configured — with no key,
    nothing is registered and the router is exactly the pre-Groq
    composition. While keyed, catalogue rows for provider ``groq``
    are servable unless explicitly ``disabled`` (the operator veto),
    and the adapter's verified free-plan models are registered even
    when a deployment's catalogue predates them, subject to the same
    veto. A model id already claimed by an earlier registration
    (e.g. the same id served through OpenRouter) is left to that
    registration — one router name names one backend.
    """
    if not settings.groq_api_key:
        return
    servable = {
        row.model_id
        for row in model_registry.direct_adapter_models(rows, "groq", adapter_available=True)
    }
    vetoed = model_registry.disabled_model_ids(rows, "groq")
    for model_id in dict.fromkeys([*servable, *GROQ_FREE_PLAN_MODELS]):
        if model_id in vetoed or model_id in router.names:
            continue
        router.register(
            model_id,
            GroqBackend(
                model_id,
                api_key=settings.groq_api_key,
                timeout=settings.external_llm_timeout,
            ),
            kind=BackendKind.EXTERNAL,
        )


def planning_pin(app: FastAPI, router: ModelRouter) -> str:
    """Which backend name the agent paths pin to (MT2/MT3).

    The operative registry's default model wins when it names a
    registered backend (an OpenRouter slug, or the local backend);
    otherwise the historical pin — the env-configured external backend
    (``EXTERNAL_NAME``) — applies, preserving the exact pre-registry
    behaviour, including its failure mode when no external backend is
    configured.
    """
    store = getattr(app.state, "task_store", None)
    if store is not None:
        try:
            default = model_registry.resolve_default(store)
        except Exception:  # noqa: BLE001 - registry must not break routing
            default = None
        if default is not None:
            if default.provider == "openrouter" and default.model_id in router.names:
                return default.model_id
            if default.provider == "local" and LOCAL_NAME in router.names:
                return LOCAL_NAME
    return EXTERNAL_NAME


def build_router(app: FastAPI, settings: Settings, *, store: Any = None) -> ModelRouter:
    """Compose a router from ``app.state.engine`` and ``app.state.external_backend``.

    The local engine stays the source of truth (so it can be swapped or cleared
    at runtime). Routing policy:
      * local model is the default whenever it is loaded;
      * the external model is only a fallback when ``external_fallback`` is on;
      * with no local model, nothing is routed by default (the API returns 503),
        but an external model can still be requested explicitly by name.

    When ``store`` (a TaskStore) is given, the operative registry adds
    its eligible OpenRouter models as slug-named backends (MT2/MT3);
    callers that pass no store get exactly the pre-registry composition.
    """
    router = ModelRouter()
    engine = getattr(app.state, "engine", None)
    external = getattr(app.state, "external_backend", None)

    if engine is not None:
        router.register(LOCAL_NAME, LocalBackend(engine), kind=BackendKind.CUSTOM)
    if external is not None:
        router.register(EXTERNAL_NAME, external, kind=BackendKind.EXTERNAL)

    if engine is not None:
        fallbacks = (EXTERNAL_NAME,) if external is not None and settings.external_fallback else ()
        router.set_policy(RoutingPolicy(default=LOCAL_NAME, fallbacks=fallbacks))

    if store is not None:
        _register_registry_models(router, settings, store, external=external)
    return router
