"""The planner (Technical Spec V3 §2/§6.3): inspect + plan ONLY.

The planner reads the ingested repository snapshot, builds its
prompt exclusively through ``context.py`` (the only prompt-assembly
site), calls the model through an injected ``complete`` callable,
parses the reply into the plan schema and persists a versioned plan.
It imports no execution machinery: nothing in this module can run a
command, apply a patch or push anything. The pure diff machinery is
re-exported from ``apps/api/core/agent.py`` (it stays there; moving
it is out of scope for Phase 1).

Planning failures never fabricate a plan: the task fails with
``failure_reason = planner_error`` (§5.1) and may be re-planned.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from apps.api.core import agent as _legacy_agent
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.redaction import redact_value
from apps.api.core.task_store import PlanRecord, TaskRecord, TaskStore

from packages.agent_engine import approvals as approval_engine
from packages.agent_engine import context as ctx
from packages.agent_engine import tools as registry
from packages.agent_engine.schemas import (
    GeneratedPlan,
    InspectionSummary,
    PlanAction,
    PlanStep,
    ProposedChange,
)
from packages.agent_engine.specialists import SpecialistProfile

# Re-exported pure diff machinery (single source of truth stays in
# apps/api/core/agent.py).
parse_unified_diff = _legacy_agent.parse_unified_diff
apply_diff = _legacy_agent.apply_diff
file_contents_from_index = _legacy_agent.file_contents_from_index
changed_file_contents = _legacy_agent.changed_file_contents
PatchProposal = _legacy_agent.PatchProposal

CompleteFn = Callable[[str], Awaitable[str]]
ChargeFn = Callable[[], None]


@dataclass
class ServingIdentity:
    """The serving record of the model calls behind a planning run (MT3).

    The route layer's completion callable updates this holder from each
    gateway result's provider/model identity; ``run_planning`` persists
    it onto the plan row, so ``plans.model_provider`` names the provider
    that actually served — not a configured guess. All completions in
    one planning run go to the same pinned backend, so the most recent
    identity is the run's identity. Left unset (no completer reports
    one), the plan keeps ``model_provider = None`` — an honest absence,
    never a fabricated attribution.
    """

    provider: str | None = None
    model_id: str | None = None

_LANGUAGE_BY_EXT = {
    ".py": "python",
    ".js": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".jsx": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".md": "markdown",
    ".json": "json",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".toml": "toml",
    ".html": "html",
    ".css": "css",
}


class PlannerError(Exception):
    """The model output could not be turned into a valid plan."""


def inspect_repository(repo: IngestedRepo) -> tuple[InspectionSummary, dict[str, str]]:
    """Summarise the ingested snapshot and rebuild file contents."""
    contents = file_contents_from_index(repo.index)
    languages = sorted(
        {
            _LANGUAGE_BY_EXT[ext]
            for path in contents
            for ext in ["." + path.rsplit(".", 1)[-1].lower()] if "." in path
            if ext in _LANGUAGE_BY_EXT
        }
    )
    stats = repo.index.stats
    summary = InspectionSummary(
        file_count=getattr(stats, "files_indexed", len(contents)),
        chunk_count=getattr(stats, "chunks", len(repo.index.chunks)),
        total_bytes=repo.size_bytes,
        languages=tuple(languages),
        excerpt_paths=(),
    )
    return summary, contents


def _extract_json(text: str) -> dict[str, Any]:
    fence = re.search(r"```(?:json)?[ \t]*\n(.*?)```", text, re.DOTALL)
    candidate = fence.group(1) if fence else text
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start < 0 or end <= start:
        raise PlannerError("model reply contained no JSON object")
    try:
        data = json.loads(candidate[start : end + 1])
    except json.JSONDecodeError as exc:
        raise PlannerError(f"model reply was not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PlannerError("model reply JSON was not an object")
    return data


def _parse_generated(
    data: dict[str, Any],
    *,
    task: TaskRecord,
    contents: dict[str, str],
    inspection: InspectionSummary,
    model_name: str,
    max_steps: int,
    allowed_tools: tuple[str, ...] | None = None,
) -> tuple[GeneratedPlan, list[dict[str, Any]], dict[str, Any]]:
    """Validate raw model JSON into a GeneratedPlan + change rows.

    Returns the plan, the FileChange row values (ids pre-assigned so
    apply-patch / push-pr actions can bind the exact change set) and
    kind-specific extras (the debug block for debug tasks)."""
    summary = str(data.get("summary") or "").strip()
    if not summary:
        raise PlannerError("plan summary missing")

    raw_steps = data.get("steps") or []
    steps: list[PlanStep] = []
    for i, raw in enumerate(raw_steps[:max_steps]):
        if not isinstance(raw, dict):
            continue
        steps.append(
            PlanStep(
                id=str(raw.get("id") or f"s{i + 1}"),
                title=str(raw.get("title") or f"Step {i + 1}")[:200],
                detail=str(raw.get("detail") or "")[:1000],
            )
        )
    if not steps:
        steps = [PlanStep(id="s1", title="Implement the requested change", detail=summary[:500])]
    step_ids = {s.id for s in steps}
    default_step = steps[0].id

    # Specialist subset (T12): when planning runs under an
    # assignment, anything outside the subset is dropped and
    # recorded — never silently widened. Patches ARE propose-patch
    # actions, so a subset without propose-patch gets no patches.
    dropped: list[dict[str, Any]] = []
    patches_allowed = allowed_tools is None or "propose-patch" in allowed_tools
    raw_patches = data.get("patches") or []
    if not patches_allowed and raw_patches:
        dropped.append(
            {
                "tool": "propose-patch",
                "reason": "outside specialist tool subset",
                "count": len(raw_patches),
            }
        )
        raw_patches = []

    # Patches first: change ids must exist before actions bind them.
    changes: list[ProposedChange] = []
    change_rows: list[dict[str, Any]] = []
    for raw in raw_patches:
        if not isinstance(raw, dict):
            raise PlannerError("patch entry was not an object")
        path = str(raw.get("path") or "")
        diff = str(raw.get("diff") or "")
        if path not in contents:
            raise PlannerError(f"patch targets a file not in the snapshot: {path}")
        parsed = parse_unified_diff(diff)
        if parsed is None or parsed.file != path:
            raise PlannerError(f"patch diff does not parse for {path}")
        # The diff must apply cleanly to the snapshot content.
        if apply_diff(contents[path], parsed) is None:
            raise PlannerError(f"patch diff does not apply cleanly to {path}")
        change_id = str(uuid.uuid4())
        changes.append(
            ProposedChange(path=path, diff=diff, summary=str(raw.get("summary") or "")[:500])
        )
        change_rows.append(
            {
                "id": change_id,
                "file_path": path,
                "change_type": "modify",
                "diff": diff,
            }
        )
    change_ids = [row["id"] for row in change_rows]
    patched_paths = {c.path for c in changes}

    actions: list[PlanAction] = []

    def add(tool: str, arguments: dict[str, Any], rationale: str, step_id: str) -> None:
        spec = registry.get_tool(tool)
        assert spec is not None
        actions.append(
            PlanAction(
                action_id=f"a{len(actions) + 1}",
                step_id=step_id if step_id in step_ids else default_step,
                tool=tool,
                permission=spec.permission,
                arguments=arguments,
                rationale=rationale[:500],
            )
        )

    # Actions the planner itself performed (P0/P1 evidence).
    add("inspect-repo", {}, "Repository inspected by the planner.", default_step)
    add(
        "search-code",
        {"query": task.description[:200]},
        "Index search that grounded this plan.",
        default_step,
    )
    add("generate-plan", {}, "This plan.", default_step)
    for change in changes:
        add(
            "propose-patch",
            {"paths": [change.path]},
            change.summary or "Proposed change for review.",
            default_step,
        )

    # Model-proposed future actions (P2/P3 and any extra P0/P1).
    seen: set[str] = set()
    for raw in data.get("actions") or []:
        if not isinstance(raw, dict):
            raise PlannerError("action entry was not an object")
        tool = str(raw.get("tool") or "")
        arguments = raw.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise PlannerError("action arguments were not an object")
        if allowed_tools is not None and tool not in allowed_tools:
            # Out-of-subset proposal under a specialist assignment:
            # dropped and recorded, not a planning failure — the
            # specialist simply has no such authority.
            dropped.append(
                {
                    "tool": tool,
                    "action_id": str(raw.get("action_id") or ""),
                    "reason": "outside specialist tool subset",
                }
            )
            continue
        if tool == "apply-patch":
            # Bound by the planner (author of record) BEFORE schema
            # validation: the model's own arguments are replaced with
            # the exact change-id set this plan proposes, so approval
            # covers precisely those changes.
            if not change_ids:
                raise PlannerError("apply-patch proposed with no file changes to apply")
            arguments = {"change_ids": change_ids}
        error = registry.validate_action(tool, arguments)
        if error:
            raise PlannerError(error)
        if tool in ("inspect-repo", "generate-plan"):
            continue  # already recorded above
        if tool == "restore-checkpoint":
            # Restores are user-requested and server-authored; a model
            # proposing one fails planning, always.
            raise PlannerError("restore-checkpoint cannot be planned")
        if tool == "propose-patch":
            paths = [str(p) for p in arguments.get("paths") or []]
            if not set(paths) & patched_paths:
                continue  # patches already carry their propose-patch actions
        if tool == "push-pr":
            # The planner is the author of record for the binding values:
            # approval must cover the exact repo, branch and change set.
            arguments = {
                "repo_id": task.repository_id,
                "branch": f"aethermind/task-{task.id[:8]}",
                "change_ids": change_ids,
                "title": task.description.splitlines()[0][:120] if task.description else "AetherMind changes",
            }
            if not change_ids:
                raise PlannerError("push-pr proposed with no file changes to push")
        # Dedupe identical actions — but actions the model gave
        # distinct ids are distinct plan steps even when tool and
        # arguments match (a debug plan's reproduction and regression
        # runs are both `run-test: pytest`, and both must survive).
        key = json.dumps(
            [tool, arguments, str(raw.get("action_id") or "")],
            sort_keys=True,
            default=str,
        )
        if key in seen:
            continue
        seen.add(key)
        add(tool, arguments, str(raw.get("rationale") or ""), str(raw.get("step_id") or ""))

    if allowed_tools is not None:
        # The planner's own recorded actions are filtered by the same
        # subset (every built-in includes them, but a definition is
        # data — the filter, not the seed, is the guarantee).
        kept: list[PlanAction] = []
        for action in actions:
            if action.tool in allowed_tools:
                kept.append(action)
            else:
                dropped.append(
                    {
                        "tool": action.tool,
                        "action_id": action.action_id,
                        "reason": "outside specialist tool subset",
                    }
                )
        actions = kept

    extras: dict[str, Any] = {}
    if dropped:
        extras["specialist_dropped"] = dropped
    if task.kind == "debug":
        run_actions = [a for a in actions if a.tool in ("run-build", "run-test")]
        if not run_actions:
            raise PlannerError(
                "a debug plan must include a run-build/run-test reproduction command"
            )
        # The server stamps the reproduction/regression roles: the
        # first run action reproduces the reported error on the
        # unmodified code; later run actions are regression checks.
        for index, action in enumerate(run_actions):
            if "purpose" not in action.arguments:
                action.arguments["purpose"] = "reproduce" if index == 0 else "regression"
        extras["debug"] = {
            "error_report": task.description[:2000],
            "root_cause": str(data.get("root_cause") or "")[:2000],
            "reproduction_action_id": run_actions[0].action_id,
        }

    plan = GeneratedPlan(
        summary=summary[:2000],
        steps=tuple(steps),
        actions=tuple(actions),
        changes=tuple(changes),
        inspection=inspection,
        model_name=model_name,
    )
    return plan, change_rows, extras


async def run_planning(
    store: TaskStore,
    *,
    task: TaskRecord,
    repo: IngestedRepo,
    complete: CompleteFn,
    charge: ChargeFn,
    model_name: str,
    max_steps: int = 6,
    chunks_per_step: int = 6,
    failure_block: str | None = None,
    serving: ServingIdentity | None = None,
    specialist: SpecialistProfile | None = None,
) -> PlanRecord:
    """Inspect, plan, persist and request approval for one task.

    Raises PlannerError (task already marked failed) on any planning
    failure; re-raises unexpected exceptions after the same marking.
    """
    current = store.get_task(task.owner_user_id, task.id)
    assert current is not None
    if current.current_plan_id:
        old_plan = store.get_plan(task.owner_user_id, current.current_plan_id)
        if old_plan is not None and old_plan.status in (
            "pending_approval",
            "approved",
            "expired",
            "draft",
        ):
            store.supersede_plan(task=current, plan=old_plan)
            current = store.get_task(task.owner_user_id, task.id)
            assert current is not None
    store.transition_task(
        current,
        to_status="inspecting",
        event_type="task.updated",
        payload={"phase": "inspecting"},
    )
    try:
        inspection, contents = inspect_repository(repo)
        hits = repo.index.search(task.description, k=chunks_per_step * 2)
        excerpt_paths: list[str] = []
        file_blocks: list[str] = []
        seen_paths: set[str] = set()
        for hit in hits:
            path = hit.chunk.path
            if path in seen_paths or path not in contents:
                continue
            seen_paths.add(path)
            excerpt_paths.append(path)
            file_blocks.append(ctx.wrap_repo_file(path, contents[path][:6000]))
            if len(file_blocks) >= 6:
                break
        inspection = InspectionSummary(
            file_count=inspection.file_count,
            chunk_count=inspection.chunk_count,
            total_bytes=inspection.total_bytes,
            languages=inspection.languages,
            excerpt_paths=tuple(excerpt_paths),
        )
        current = store.get_task(task.owner_user_id, task.id)
        assert current is not None
        inspected_payload: dict[str, Any] = dict(inspection.to_dict())
        if specialist is not None:
            inspected_payload["specialist_name"] = specialist.name
            inspected_payload["specialist_slug"] = specialist.slug
            inspected_payload["assignment_id"] = specialist.assignment_id
        store.append_event(
            owner_user_id=task.owner_user_id,
            project_id=task.project_id,
            session_id=task.session_id,
            task_id=task.id,
            event_type="repository.inspected",
            actor="planner",
            payload=redact_value(inspected_payload),
        )
        store.transition_task(current, to_status="planning")
        # Project DNA (Phase 2): the project's persistent profile, when
        # one has been captured, rides along as delimited owner data so
        # the planner does not rediscover the project from scratch.
        dna_block: str | None = None
        dna_record = store.get_memory_record(
            task.owner_user_id, task.project_id, "project_dna"
        )
        if dna_record is not None:
            dna_block = ctx.wrap_project_dna(dna_record.content)
        # Architecture Intelligence (Rev 2.0 Capability 1): the
        # latest dependency-graph summary rides along as delimited
        # structural evidence, so plans can cite modules, coupling
        # and cycles instead of rediscovering them from chunks.
        architecture_block: str | None = None
        snapshot_getter = getattr(store, "get_latest_architecture_snapshot", None)
        if snapshot_getter is not None:
            snapshot = snapshot_getter(task.owner_user_id, task.project_id)
            if snapshot is not None:
                from packages.agent_engine import architecture_service

                architecture_block = ctx.wrap_architecture(
                    architecture_service.planner_architecture_summary(snapshot)
                )
        spec_block = (
            ctx.specialist_block(
                name=specialist.name,
                system_prompt_scope=specialist.system_prompt_scope,
                allowed_tools=specialist.allowed_tools,
                scope_note=specialist.scope_note,
            )
            if specialist is not None
            else None
        )
        # Plugin tools (T14): the owner's invocable plugin tools are
        # advertised in the prompt and registered as dynamic tools
        # for this planning pass, so plugin actions validate through
        # the same registry gate as native ones.
        from packages.agent_engine import plugins as plugin_bridge

        plugin_specs = plugin_bridge.plugin_tool_specs(store, task.owner_user_id)
        plugin_block = plugin_bridge.plugin_prompt_block(plugin_specs)
        with registry.dynamic_tools(plugin_specs):
            if task.kind == "debug":
                prompt = ctx.build_debug_prompt(
                    task_description=task.description,
                    inspection_block=json.dumps(inspection.to_dict(), indent=2),
                    file_blocks=file_blocks,
                    max_steps=max_steps,
                    dna_block=dna_block,
                    architecture_block=architecture_block,
                    specialist_block=spec_block,
                    plugin_block=plugin_block,
                )
            else:
                prompt = ctx.build_planner_prompt(
                    task_description=task.description,
                    inspection_block=json.dumps(inspection.to_dict(), indent=2),
                    file_blocks=file_blocks,
                    max_steps=max_steps,
                    dna_block=dna_block,
                    failure_block=failure_block,
                    architecture_block=architecture_block,
                    specialist_block=spec_block,
                    plugin_block=plugin_block,
                )
            reply = await complete(prompt)
            charge()
            data = _extract_json(reply)
            plan, change_rows, extras = _parse_generated(
                data,
                task=task,
                contents=contents,
                inspection=inspection,
                model_name=model_name,
                max_steps=max_steps,
                allowed_tools=specialist.allowed_tools if specialist is not None else None,
            )
    except Exception as exc:
        failed = store.get_task(task.owner_user_id, task.id)
        if failed is not None and failed.status in ("inspecting", "planning"):
            store.transition_task(
                failed,
                to_status="failed",
                failure_reason="planner_error",
                event_type="task.failed",
                payload={"reason": "planner_error"},
            )
        if specialist is not None:
            store.update_agent_assignment(
                task.owner_user_id, specialist.assignment_id, {"status": "failed"}
            )
        if isinstance(exc, PlannerError):
            raise
        raise PlannerError(str(exc)) from exc

    current = store.get_task(task.owner_user_id, task.id)
    assert current is not None
    version = store.next_plan_version(task.id)
    now = _now_iso()
    plan_id = str(uuid.uuid4())
    actions_json = [a.to_dict() for a in plan.actions]
    plan_data = {
        "summary": plan.summary,
        "steps": [s.to_dict() for s in plan.steps],
        "actions": actions_json,
        "inspection": plan.inspection.to_dict(),
        "changes": [
            {"id": row["id"], "path": row["file_path"], "summary": change.summary}
            for row, change in zip(change_rows, plan.changes, strict=True)
        ],
    }
    if extras.get("debug"):
        plan_data["debug"] = extras["debug"]
    if specialist is not None:
        # Persisted specialist metadata: the attribution anchor for
        # the UI/timeline AND the executor's enforcement set.
        specialist_data: dict[str, Any] = dict(specialist.metadata())
        specialist_data["dropped_actions"] = extras.get("specialist_dropped", [])
        plan_data["specialist"] = specialist_data
    plan_values = {
        "id": plan_id,
        "task_id": task.id,
        "owner_user_id": task.owner_user_id,
        "version": version,
        "status": "draft",
        "plan_json": json.dumps(redact_value(plan_data), sort_keys=True),
        "action_set_hash": approval_engine.action_set_hash(actions_json),
        "model_provider": serving.provider if serving is not None else None,
        "model_id": (serving.model_id if serving is not None and serving.model_id else model_name),
        "supersedes_plan_id": current.current_plan_id,
        "created_at": now,
    }
    execution_values: list[dict[str, Any]] = []
    for action in plan.actions:
        if action.permission not in ("P0", "P1"):
            continue
        execution_values.append(
            {
                "id": str(uuid.uuid4()),
                "task_id": task.id,
                "plan_id": plan_id,
                "approval_id": None,
                "owner_user_id": task.owner_user_id,
                "action_id": action.action_id,
                "tool": action.tool,
                "permission_level": action.permission,
                "arguments_json": json.dumps(
                    redact_value(action.arguments), sort_keys=True
                ),
                "status": "succeeded",
                "result_summary": _performed_summary(action, plan),
                "error": None,
                "started_at": now,
                "finished_at": now,
            }
        )
    propose_execution = {
        a.arguments.get("paths", [None])[0]: e["id"]
        for a, e in zip(
            [a for a in plan.actions if a.permission in ("P0", "P1")],
            execution_values,
            strict=True,
        )
        if a.tool == "propose-patch"
    }
    file_change_values: list[dict[str, Any]] = []
    for row in change_rows:
        file_change_values.append(
            {
                "id": row["id"],
                "task_id": task.id,
                "plan_id": plan_id,
                "tool_execution_id": propose_execution.get(row["file_path"]),
                "owner_user_id": task.owner_user_id,
                "file_path": row["file_path"],
                "change_type": row["change_type"],
                "diff": redact_value(row["diff"]),
                "status": "proposed",
                "created_at": now,
                "updated_at": now,
            }
        )
    persisted = store.persist_plan_bundle(
        task=current,
        plan_values=plan_values,
        execution_values=execution_values,
        file_change_values=file_change_values,
    )
    if specialist is not None:
        store.update_agent_assignment(
            task.owner_user_id,
            specialist.assignment_id,
            {"status": "planned", "plan_id": persisted.id},
        )
        store.append_event(
            owner_user_id=task.owner_user_id,
            project_id=task.project_id,
            session_id=task.session_id,
            task_id=task.id,
            plan_id=persisted.id,
            event_type="specialist.planned",
            actor="planner",
            payload={
                "specialist_name": specialist.name,
                "specialist_slug": specialist.slug,
                "assignment_id": specialist.assignment_id,
                "allowed_tools": list(specialist.allowed_tools),
                "dropped_actions": extras.get("specialist_dropped", []),
            },
        )
    current = store.get_task(task.owner_user_id, task.id)
    assert current is not None
    approval_engine.request_approval(store, task=current, plan=persisted)
    return persisted


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _performed_summary(action: PlanAction, plan: GeneratedPlan) -> str:
    if action.tool == "inspect-repo":
        stats = plan.inspection
        return (
            f"Inspected {stats.file_count} files / {stats.chunk_count} chunks "
            f"({stats.total_bytes} bytes)."
        )
    if action.tool == "search-code":
        return f"Index search returned excerpts from {len(plan.inspection.excerpt_paths)} files."
    if action.tool == "generate-plan":
        return f"Plan generated by {plan.model_name}."
    if action.tool == "propose-patch":
        paths = action.arguments.get("paths") or []
        return f"Proposed diff for {paths[0] if paths else '?'}, awaiting review."
    return "Performed during planning."


__all__ = [
    "PatchProposal",
    "PlannerError",
    "ServingIdentity",
    "apply_diff",
    "changed_file_contents",
    "file_contents_from_index",
    "inspect_repository",
    "parse_unified_diff",
    "run_planning",
]
