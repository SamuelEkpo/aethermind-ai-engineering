"""Specialist Agents framework (Rev 2.0 Capability 8, T12).

A specialist is a **role over the existing planner/executor/approval
engine** — never an independent agent with its own permissions:

- a definition is data (name, prompt scope, a tool subset of the
  existing registry, optional model preference), seeded as rows in
  ``agent_definitions``;
- an assignment links one definition to one task with a user scope
  note (``agent_assignments``) — Batch G's adaptation of T12's
  "delegation as subtasks": Batch D / T8 (the general subtask graph)
  was not built, so delegation is an assignment + a plan produced
  under it on the SAME task, sharing the task's single approval
  trail, instead of child tasks;
- planning under an assignment is scoped by the profile (prompt
  scope + scope note + subset), and any model-proposed action
  outside the subset is dropped at planning and recorded;
- execution under an assignment is enforced in the executor: an
  action whose tool is outside the subset is refused there — the
  same layer that enforces approvals — even when the parent task
  holds a granted approval for it, and the refusal is recorded as
  an event. Specialists get NO standing authority: P2/P3 actions
  still require the normal action-set approval.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from packages.agent_engine import tools as registry

_READ = ["inspect-repo", "search-code", "read-file"]
_CORE = ["generate-plan"]

BUILTIN_SPECIALISTS: tuple[dict[str, Any], ...] = (
    {
        "slug": "testing",
        "name": "Testing Specialist",
        "description": (
            "Writes and runs tests: proposes test files and test "
            "commands, applies them only through the normal approved "
            "plan flow, and verifies with run-test / run-build."
        ),
        "system_prompt_scope": (
            "Focus exclusively on test coverage and verification: "
            "identify untested behaviour, propose focused tests for "
            "it, and verify with the project's test commands. Do not "
            "change production behaviour except where a test exposes "
            "a defect and the task explicitly asks for the fix."
        ),
        "allowed_tools": [
            *_READ, *_CORE, "propose-patch", "apply-patch", "run-build", "run-test",
        ],
        "model_preference": None,
    },
    {
        "slug": "documentation",
        "name": "Documentation Specialist",
        "description": (
            "Writes and updates documentation: reads the code, "
            "proposes documentation changes and applies them through "
            "the normal approved plan flow. No build/test execution."
        ),
        "system_prompt_scope": (
            "Focus exclusively on documentation: READMEs, docstrings, "
            "guides and comments. Ground every statement in the code "
            "shown; never document behaviour the code does not have. "
            "Do not change executable behaviour."
        ),
        "allowed_tools": [*_READ, *_CORE, "propose-patch", "apply-patch"],
        "model_preference": None,
    },
    {
        "slug": "code-review",
        "name": "Code Review Specialist",
        "description": (
            "Read-only review: inspects and searches the code and "
            "reports findings as a plan. It cannot propose patches, "
            "apply changes or run commands."
        ),
        "system_prompt_scope": (
            "Review the code in scope and report findings: defects, "
            "risks, inconsistencies and missing tests, each grounded "
            "in the file evidence shown. You are read-only — propose "
            "no changes and run nothing; your plan's steps are the "
            "review findings for the developer to act on."
        ),
        "allowed_tools": [*_READ, *_CORE],
        "model_preference": None,
    },
    {
        "slug": "debugging",
        "name": "Debugging Specialist",
        "description": (
            "Investigates defects: reproduces first, diagnoses from "
            "evidence, and proposes a fix through the normal approved "
            "plan flow (works with the existing debug task kind)."
        ),
        "system_prompt_scope": (
            "Focus exclusively on the reported defect: reproduce it "
            "before proposing anything, ground the root cause in "
            "evidence, and keep the fix minimal and targeted. If the "
            "error does not reproduce, say so honestly."
        ),
        "allowed_tools": [
            *_READ, *_CORE, "propose-patch", "apply-patch", "run-build", "run-test",
        ],
        "model_preference": None,
    },
    {
        "slug": "security-review",
        "name": "Security Review Specialist",
        "description": (
            "Read-only security review: inspects the code for "
            "vulnerabilities, unsafe patterns and secret handling, "
            "and reports findings as a plan. It cannot change or "
            "run anything."
        ),
        "system_prompt_scope": (
            "Review the code in scope for security issues only: "
            "injection, authentication/authorisation flaws, unsafe "
            "deserialisation, secret exposure, unsafe file/network "
            "handling. Ground every finding in file evidence and "
            "rate its severity honestly. You are read-only — propose "
            "no changes and run nothing."
        ),
        "allowed_tools": [*_READ, *_CORE],
        "model_preference": None,
    },
)


@dataclass(frozen=True)
class SpecialistProfile:
    """The runtime view of one assignment: definition + scope note.

    Built by the route layer from the stored definition/assignment
    rows and passed into planning; the executor re-derives its
    enforcement set from the plan's persisted specialist metadata
    (written by the planner from this profile), so enforcement never
    depends on mutable definition rows."""

    assignment_id: str
    definition_id: str
    slug: str
    name: str
    system_prompt_scope: str
    allowed_tools: tuple[str, ...]
    scope_note: str
    model_preference: str | None = None

    def metadata(self) -> dict[str, Any]:
        """The block persisted into plan_data for attribution +
        executor enforcement."""
        return {
            "assignment_id": self.assignment_id,
            "definition_id": self.definition_id,
            "slug": self.slug,
            "name": self.name,
            "scope_note": self.scope_note,
            "allowed_tools": list(self.allowed_tools),
        }


def validate_subset(allowed_tools: Any) -> list[str]:
    """Validate a definition's tool subset against the registry.

    Returns the cleaned subset; raises ValueError on any tool that
    is not a registered, enabled tool — a definition can never widen
    authority beyond the registry, and ``restore-checkpoint`` is
    excluded outright (restores are server-authored only)."""
    if not isinstance(allowed_tools, list) or not allowed_tools:
        raise ValueError("allowed_tools must be a non-empty list")
    cleaned: list[str] = []
    for name in allowed_tools:
        spec = registry.get_tool(str(name))
        if spec is None or not spec.enabled:
            raise ValueError(f"unknown or disabled tool in specialist subset: {name}")
        if spec.name == "restore-checkpoint":
            raise ValueError("restore-checkpoint can never be delegated to a specialist")
        if spec.name not in cleaned:
            cleaned.append(spec.name)
    return cleaned


def parse_allowed_tools(raw: str) -> tuple[str, ...]:
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return ()
    if not isinstance(data, list):
        return ()
    return tuple(str(name) for name in data)


__all__ = [
    "BUILTIN_SPECIALISTS",
    "SpecialistProfile",
    "parse_allowed_tools",
    "validate_subset",
]
