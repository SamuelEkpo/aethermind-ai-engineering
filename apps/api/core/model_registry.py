"""The operative model registry (MMIS-002).

Before Batch M-A the ``models`` table was a mirror: rows existed, but
routing never read them, capabilities were an unvalidated ``task_types``
list, and "default" meant three different things in three places. This
module is the single read path that makes the registry *operative*:

* capability JSON is normalized to the MMIS-002 boolean shape
  (``text`` / ``vision`` / ``toolCalling`` / ``structuredOutput`` /
  ``streaming``), with the legacy ``task_types`` shape mapped honestly
  (a legacy row described a text model — nothing more is claimed);
* eligibility is one rule: ``status == "active"`` AND ``enabled`` — a
  disabled or unavailable model cannot be selected, anywhere;
* the default is one rule: the eligible row flagged ``is_default``
  (falling back to the first eligible row), per MT2.

Credentials never live here — provider keys stay in environment/secret
storage (Rev 3.0 §5); the registry holds catalogue facts only.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from apps.api.core.task_store import ModelRecord, TaskStore

PROVIDERS = ("local", "openrouter", "groq", "openai", "anthropic", "google", "xai")

STATUS_ACTIVE = "active"
STATUS_DISABLED = "disabled"
STATUS_UNAVAILABLE = "unavailable"
STATUSES = (STATUS_ACTIVE, STATUS_DISABLED, STATUS_UNAVAILABLE)

CAPABILITY_KEYS = ("text", "vision", "toolCalling", "structuredOutput", "streaming")


def normalize_capabilities(raw: str | dict[str, Any] | None) -> dict[str, bool]:
    """Coerce stored capability JSON into the MMIS-002 boolean shape.

    Accepts the current boolean shape (values coerced to bool, unknown
    keys dropped) and the legacy ``{"task_types": [...]}`` shape (a text
    model; ``generate``/``planning``/``patch_proposal`` are task types,
    not capabilities, so nothing beyond text is inferred). Anything
    unparseable degrades to text-only rather than raising — a registry
    read must never break a request path.
    """
    caps = dict.fromkeys(CAPABILITY_KEYS, False)
    data: Any = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
    if isinstance(data, dict):
        if "task_types" in data:
            caps["text"] = True
            return caps
        for key in CAPABILITY_KEYS:
            if key in data:
                caps[key] = bool(data[key])
        return caps
    caps["text"] = True
    return caps


def capabilities_of(record: ModelRecord) -> dict[str, bool]:
    return normalize_capabilities(record.capabilities_json)


def is_eligible(record: ModelRecord) -> bool:
    """The one eligibility rule: active status AND the enabled flag."""
    return record.status == STATUS_ACTIVE and bool(record.enabled)


def eligible_models(store: TaskStore) -> list[ModelRecord]:
    return [row for row in store.list_models() if is_eligible(row)]


def direct_adapter_models(
    rows: Iterable[ModelRecord], provider: str, *, adapter_available: bool
) -> list[ModelRecord]:
    """Registry rows a direct provider adapter may serve at runtime.

    Direct adapters (MMIS-003, MT4–MT6) resolve availability at runtime
    — e.g. the Gemini adapter exists only when ``GEMINI_API_KEY`` is
    configured — so a catalogue row's seeded ``status`` cannot know it:
    the provider rows were seeded ``unavailable`` + disabled precisely
    because no adapter existed yet. The honest resolution, without ever
    rewriting rows from code: when the adapter is available, its
    provider's rows are servable *unless* a row is explicitly
    ``disabled`` — that status is an operator veto and always wins.
    When the adapter is unavailable, nothing is servable.
    """
    if not adapter_available:
        return []
    return [row for row in rows if row.provider == provider and row.status != STATUS_DISABLED]


def disabled_model_ids(rows: Iterable[ModelRecord], provider: str) -> set[str]:
    """Model ids under an explicit operator veto for one provider."""
    return {
        row.model_id for row in rows if row.provider == provider and row.status == STATUS_DISABLED
    }


def resolve_default(store: TaskStore) -> ModelRecord | None:
    """The one default rule: the eligible ``is_default`` row, else the
    first eligible row, else None (no model may be selected)."""
    eligible = eligible_models(store)
    for row in eligible:
        if row.is_default:
            return row
    return eligible[0] if eligible else None


__all__ = [
    "CAPABILITY_KEYS",
    "PROVIDERS",
    "STATUSES",
    "STATUS_ACTIVE",
    "STATUS_DISABLED",
    "STATUS_UNAVAILABLE",
    "capabilities_of",
    "direct_adapter_models",
    "disabled_model_ids",
    "eligible_models",
    "is_eligible",
    "normalize_capabilities",
    "resolve_default",
]
