"""The tool registry (Technical Spec V3 §8.1) — code, not DB rows.

Every action a plan may contain names a tool from this registry and
inherits its permission level. Levels follow Spec V2: P0 read-only,
P1 plan/propose, P2 modify/execute (approval required), P3
destructive/secrets/deploy-class (explicit approval required).

Phase notes:

- Phase 1 registered ``apply-patch`` **disabled**; Phase 2 enables it
  (the executor handler applies exactly the approved FileChange set
  to the task's managed workspace, behind a checkpoint).
- ``restore-checkpoint`` (Phase 2) returns a task workspace to an
  Engineering Checkpoint. It only ever appears in restore plans the
  server itself authors — the planner never proposes it — and it is
  approval-gated like every other P2 action.
- There is deliberately **no generic ``run-command`` tool**: shell
  access exists only as the exact approved ``run-build``/``run-test``
  command strings, executed by the broker.
- ``push-pr`` arguments fix the target repository, the branch name and
  the exact set of FileChange ids — approval covers those values.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from packages.agent_engine.schemas import PERMISSION_LEVELS


@dataclass(frozen=True)
class ToolSpec:
    name: str
    permission: str
    description: str
    argument_schema: dict[str, Any]
    enabled: bool = True
    phase: int = 1


_STR = {"type": "string"}
_OBJ = {"type": "object"}

TOOL_REGISTRY: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        ToolSpec(
            name="inspect-repo",
            permission="P0",
            description="Read repository structure and index statistics.",
            argument_schema={"type": "object", "properties": {"scope": _STR}},
        ),
        ToolSpec(
            name="search-code",
            permission="P0",
            description="Search the repository index for relevant code.",
            argument_schema={
                "type": "object",
                "properties": {"query": _STR},
                "required": ["query"],
            },
        ),
        ToolSpec(
            name="read-file",
            permission="P0",
            description="Read one file's content from the ingested snapshot.",
            argument_schema={
                "type": "object",
                "properties": {"path": _STR},
                "required": ["path"],
            },
        ),
        ToolSpec(
            name="generate-plan",
            permission="P1",
            description="Produce the persisted, versioned plan itself.",
            argument_schema=_OBJ,
        ),
        ToolSpec(
            name="propose-patch",
            permission="P1",
            description="Propose a unified diff for human review (never applied in Phase 1).",
            argument_schema={
                "type": "object",
                "properties": {"paths": {"type": "array", "items": _STR}},
                "required": ["paths"],
            },
        ),
        ToolSpec(
            name="run-build",
            permission="P2",
            description="Run the exact approved build command in the sandbox, via the broker.",
            argument_schema={
                "type": "object",
                "properties": {"command": _STR},
                "required": ["command"],
            },
        ),
        ToolSpec(
            name="run-test",
            permission="P2",
            description="Run the exact approved test command in the sandbox, via the broker.",
            argument_schema={
                "type": "object",
                "properties": {"command": _STR},
                "required": ["command"],
            },
        ),
        ToolSpec(
            name="apply-patch",
            permission="P2",
            description=(
                "Apply exactly the approved FileChange set to the task's "
                "managed workspace (Phase 2). A checkpoint of the tree is "
                "created first; application is hash-verified and "
                "all-or-nothing."
            ),
            argument_schema={
                "type": "object",
                "properties": {"change_ids": {"type": "array", "items": _STR}},
                "required": ["change_ids"],
            },
            enabled=True,
            phase=2,
        ),
        ToolSpec(
            name="restore-checkpoint",
            permission="P2",
            description=(
                "Restore the task workspace to an Engineering Checkpoint "
                "(Phase 2). Server-authored restore plans only; never "
                "proposed by the planner."
            ),
            argument_schema={
                "type": "object",
                "properties": {"checkpoint_id": _STR},
                "required": ["checkpoint_id"],
            },
            enabled=True,
            phase=2,
        ),
        ToolSpec(
            name="push-pr",
            permission="P3",
            description=(
                "Push the approved FileChanges to a new branch and open a pull "
                "request. Arguments fix repo, branch and the exact change set."
            ),
            argument_schema={
                "type": "object",
                "properties": {
                    "repo_id": _STR,
                    "branch": _STR,
                    "change_ids": {"type": "array", "items": _STR},
                    "title": _STR,
                },
                "required": ["repo_id", "branch", "change_ids"],
            },
        ),
    )
}


def get_tool(name: str) -> ToolSpec | None:
    return TOOL_REGISTRY.get(name)


def permission_of(name: str) -> str | None:
    spec = TOOL_REGISTRY.get(name)
    return spec.permission if spec else None


def requires_approval(permission: str) -> bool:
    """P2 and P3 actions require a granted approval (§8.1)."""
    return PERMISSION_LEVELS.index(permission) >= PERMISSION_LEVELS.index("P2")


def validate_action(tool: str, arguments: dict[str, Any]) -> str | None:
    """Return an error string if the action is not plannable, else None.

    Unknown tools, disabled tools and missing required arguments all
    fail planning (§8.1)."""
    spec = TOOL_REGISTRY.get(tool)
    if spec is None:
        return f"unknown tool: {tool}"
    if not spec.enabled:
        return f"tool disabled in this phase: {tool}"
    if not isinstance(arguments, dict):
        return "arguments must be an object"
    for required in spec.argument_schema.get("required", []):
        if required not in arguments or arguments[required] in (None, ""):
            return f"missing required argument: {required}"
    return None


__all__ = [
    "TOOL_REGISTRY",
    "ToolSpec",
    "get_tool",
    "permission_of",
    "requires_approval",
    "validate_action",
]
