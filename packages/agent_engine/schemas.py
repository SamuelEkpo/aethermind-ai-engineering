"""Shared value types for the agent engine (Technical Spec V3 §2/§8).

Plain dataclasses — no web framework, no database imports — so the
planner, registry, approvals and executor can all depend on them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PERMISSION_LEVELS = ("P0", "P1", "P2", "P3")


@dataclass(frozen=True)
class PlanStep:
    """One step of a persisted plan (``plans.steps_json`` entries)."""

    id: str
    title: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "detail": self.detail}


@dataclass(frozen=True)
class PlanAction:
    """One tool action bound into a plan (``plans.actions_json`` entries).

    ``arguments`` are canonicalised and hashed into the plan's
    ``action_set_hash``; approval covers exactly these values.
    """

    action_id: str
    step_id: str
    tool: str
    permission: str
    arguments: dict[str, Any] = field(default_factory=dict)
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "step_id": self.step_id,
            "tool": self.tool,
            "permission": self.permission,
            "arguments": self.arguments,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class ProposedChange:
    """A validated unified diff the planner proposes for one file."""

    path: str
    diff: str
    summary: str = ""


@dataclass(frozen=True)
class InspectionSummary:
    """What repository inspection found (§6.3): index statistics plus
    the excerpts the planner actually saw (provenance for the plan)."""

    file_count: int
    chunk_count: int
    total_bytes: int
    languages: tuple[str, ...] = ()
    excerpt_paths: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_count": self.file_count,
            "chunk_count": self.chunk_count,
            "total_bytes": self.total_bytes,
            "languages": list(self.languages),
            "excerpt_paths": list(self.excerpt_paths),
        }


@dataclass(frozen=True)
class GeneratedPlan:
    """The planner's validated output, before persistence."""

    summary: str
    steps: tuple[PlanStep, ...]
    actions: tuple[PlanAction, ...]
    changes: tuple[ProposedChange, ...]
    inspection: InspectionSummary
    model_name: str


__all__ = [
    "PERMISSION_LEVELS",
    "GeneratedPlan",
    "InspectionSummary",
    "PlanAction",
    "PlanStep",
    "ProposedChange",
]
