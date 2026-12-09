"""
Text generation endpoints.

The custom AetherMindLM is loaded once at application startup (see
apps.api.main lifespan) and stored on app.state.engine. Requests go through a
ModelRouter (see apps.api.core.routing) so an optional external model can be
selected explicitly or used as an opt-in fallback. Requests are synchronous for
now; we can move to a worker queue later without changing the public API shape.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, cast

import structlog
from fastapi import APIRouter, HTTPException, Request, Response
from packages.model_router import (
    OPENROUTER_BASE_URL,
    NoBackendAvailableError,
    UnknownBackendError,
)
from pydantic import BaseModel, Field

from apps.api.core import quota
from apps.api.core.config import settings
from apps.api.core.routing import EXTERNAL_NAME, LOCAL_NAME, build_router

router = APIRouter(prefix="/v1", tags=["generate"])
log = structlog.get_logger(__name__)

_NOT_LOADED = "Model is not loaded. Train a checkpoint and set MODEL_CHECKPOINT_DIR."
_KNOWN_MODELS = (LOCAL_NAME, EXTERNAL_NAME)


class GenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=4000)
    max_new_tokens: int = Field(64, ge=1, le=512)
    temperature: float = Field(0.8, ge=0.05, le=2.0)
    top_k: int | None = Field(40, ge=1, le=200)
    model: str | None = Field(
        None,
        max_length=64,
        description="Backend to use (see GET /v1/models). Defaults to the AetherMind model.",
    )


class GenerateResponse(BaseModel):
    prompt: str
    text: str
    completion: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    model: str = LOCAL_NAME
    backend_kind: str = "custom"
    fallback_used: bool = False
    failed_backends: list[str] = Field(default_factory=list)


class ModelInfoResponse(BaseModel):
    checkpoint: str
    tokenizer: str
    device: str
    parameters: int
    vocab_size: int
    max_seq_len: int
    d_model: int
    n_layers: int
    n_heads: int


class ModelEntry(BaseModel):
    name: str
    kind: str
    model: str | None = None
    parameters: int | None = None
    # Phase 1 (Technical Spec V3 §6.4): additive fields sourced from the
    # models mirror when a row matches; existing fields are unchanged.
    provider: str | None = None
    capabilities: dict[str, object] | None = None
    is_default: bool = False
    # MMIS-002 (MT2): additive registry fields, sourced from the same
    # record; None when no registry row matches.
    status: str | None = None
    context_window: int | None = None
    version: str | None = None


class ModelListResponse(BaseModel):
    models: list[ModelEntry]


def _engine(request: Request) -> Any:
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        raise HTTPException(status_code=503, detail=_NOT_LOADED)
    return engine


@router.post("/generate", response_model=GenerateResponse)
def generate(body: GenerateRequest, request: Request, response: Response) -> GenerateResponse:
    app = request.app
    store = getattr(app.state, "task_store", None)
    model_router = build_router(app, settings, store=store)

    if body.model is None:
        # No explicit choice: only the local model is a default. An external model
        # alone is never picked implicitly (keeps private code on-box by default).
        _engine(request)
    elif body.model not in model_router.names:
        if body.model in _KNOWN_MODELS:
            raise HTTPException(status_code=503, detail=_NOT_LOADED)
        raise HTTPException(
            status_code=400,
            detail=f"Unknown model '{body.model}'. Available: {model_router.names}",
        )

    quota.check_quota(request, "generation")
    try:
        result = model_router.generate(
            body.prompt,
            model=body.model,
            max_new_tokens=body.max_new_tokens,
            temperature=body.temperature,
            top_k=body.top_k,
        )
    except UnknownBackendError as exc:  # pragma: no cover - guarded above
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NoBackendAvailableError as exc:
        # Upstream error text can contain internal URLs: log it, expose only names.
        log.warning("generation_failed", failures=exc.failures)
        raise HTTPException(
            status_code=502,
            detail=f"Generation failed on backend(s): {sorted(exc.failures)}",
        ) from exc
    quota.record_usage(request, "generation")
    response.headers.update(quota.quota_headers(request))
    return GenerateResponse(**result)


def _provider_label(item: dict[str, Any]) -> str:
    """The provider label for a live backend, derived — never assumed (MT3).

    The backend's own provider stamp wins (the OpenRouter adapter
    stamps ``openrouter``; a direct adapter would stamp its provider);
    the local backend is ``local``; an unstamped external backend is
    labelled from its endpoint when that is OpenRouter's, else the
    honest generic ``external``. (Pre-MT3 this hardcoded ``openrouter``
    for every non-local backend — the audit's mislabel defect.)
    """
    provider = item.get("provider")
    if provider:
        return str(provider)
    if item["name"] == LOCAL_NAME:
        return "local"
    if str(item.get("base_url") or "").rstrip("/") == OPENROUTER_BASE_URL:
        return "openrouter"
    return "external"


def _merge_record(entry: ModelEntry, record: Any) -> None:
    """Merge a registry record's fields onto a models-list entry (MT2)."""
    from apps.api.core import model_registry

    entry.provider = record.provider
    entry.capabilities = cast(
        "dict[str, object]",
        model_registry.normalize_capabilities(record.capabilities_json),
    )
    entry.is_default = bool(record.is_default)
    entry.status = record.status
    entry.context_window = record.context_window
    entry.version = record.version


@router.get("/models", response_model=ModelListResponse)
def list_models(request: Request) -> ModelListResponse:
    # Phase 1 models mirror (§3.2/§6.4) + MMIS-002 registry (MT2):
    # seed/refresh the mirror from the live router configuration, merge
    # registry fields onto the router's own entries, and append
    # registry rows with no live backend (e.g. the seeded unavailable
    # provider models) so the full catalogue is visible. Best-effort —
    # the mirror must never break the existing endpoint.
    from apps.api.core.task_store import ModelRecord, get_task_store

    mirror: dict[str, ModelRecord] = {}
    described = build_router(request.app, settings).describe()
    try:
        task_store = get_task_store(request)
        existing = {row.model_id for row in task_store.list_models()}
        for item in described:
            model_id = str(item.get("model") or item["name"])
            values: dict[str, Any] = {
                "id": str(uuid.uuid4()),
                "provider": _provider_label(item),
                "model_id": model_id,
                "display_name": item["name"],
                "capabilities_json": json.dumps(
                    item.get("capabilities") or {"kind": item["kind"]}
                ),
                "is_default": 1 if item["name"] != LOCAL_NAME else 0,
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
            }
            if model_id not in existing:
                # A live backend is active by construction. For rows
                # that already exist, enabled/status are the operator's
                # registry state — a read path must never re-activate a
                # model someone disabled (MT2 operativeness).
                values["enabled"] = 1
                values["status"] = "active"
            task_store.upsert_model(values)
        mirror = {m.model_id: m for m in task_store.list_models()}
    except Exception:  # noqa: BLE001 - mirror is additive only
        mirror = {}
    entries: list[ModelEntry] = []
    matched: set[str] = set()
    for item in described:
        entry = ModelEntry(
            name=item["name"],
            kind=item["kind"],
            model=item.get("model"),
            parameters=item.get("parameters"),
        )
        record = mirror.get(str(item.get("model") or item["name"]))
        if record is not None:
            matched.add(record.model_id)
            _merge_record(entry, record)
        entries.append(entry)
    for record in mirror.values():
        if record.model_id in matched:
            continue
        entry = ModelEntry(
            name=record.model_id,
            kind="custom" if record.provider == "local" else "external",
            model=record.model_id,
        )
        _merge_record(entry, record)
        entries.append(entry)
    return ModelListResponse(models=entries)


@router.get("/model", response_model=ModelInfoResponse)
def model_info(request: Request) -> ModelInfoResponse:
    engine = _engine(request)
    return ModelInfoResponse(**engine.info())
