"""Project DNA v1 (Phase 2) — the data foundation (Rev 2.0 §3).

Every project gets a persistent engineering profile in
``memory_records`` (category ``project_dna``) so the planner does not
rediscover the project on every task: architecture summary,
languages, frameworks, dependencies, convention signals, known
issues from failed runs, and decisions from completed tasks.

Rev 2.0 discipline: DNA is **structured records with provenance**,
not free-text memory. Every section carries ``source`` (where the
facts came from) and ``confidence`` — ``fact`` for values read
directly from the index, manifests or the task ledger, ``derived``
for values computed from those facts, ``inferred`` for heuristic
signals. Nothing enters DNA silently: a refresh is an explicit data
operation (ingest/reindex/task completion), the content passes the
§9.3 redaction filter before persistence (repo-derived strings could
carry a secret-shaped string), and DNA never changes code — it is
read-only input to planning.

Architecture Intelligence (Rev 2.0 Capability 1, Batch A): when an
architecture snapshot exists for the project, the ``architecture``
section is folded from the Tree-sitter dependency graph (modules,
coupling, cycles, entry points) instead of the top-level census —
same record shape, better provenance. The planner-side contract
(one delimited DNA block) does not change.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import structlog
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.redaction import redact_value
from apps.api.core.task_store import MemoryRecord, TaskStore

from packages.agent_engine import planner as planner_module

log = structlog.get_logger(__name__)

DNA_CATEGORY = "project_dna"
DNA_VERSION = 1

_KNOWN_FRAMEWORKS = (
    "fastapi",
    "django",
    "flask",
    "pytest",
    "sqlalchemy",
    "alembic",
    "celery",
    "react",
    "next",
    "vue",
    "angular",
    "svelte",
    "express",
    "nestjs",
    "tailwindcss",
    "vite",
    "jest",
    "vitest",
)

_LINTER_CONFIGS = (
    "pyproject.toml",
    ".ruff.toml",
    "ruff.toml",
    ".eslintrc",
    ".eslintrc.json",
    ".eslintrc.js",
    "eslint.config.js",
    ".prettierrc",
    "prettier.config.js",
    "tsconfig.json",
    ".flake8",
    "mypy.ini",
    ".editorconfig",
)


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _section(values: Any, *, source: str, confidence: str) -> dict[str, Any]:
    return {"values": values, "source": source, "confidence": confidence}


def _dependency_names(contents: dict[str, str]) -> dict[str, list[str]]:
    """Dependency names declared in the project's own manifests."""
    found: dict[str, list[str]] = {}
    requirements = contents.get("requirements.txt")
    if requirements:
        names = []
        for line in requirements.splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "-")):
                continue
            name = re.split(r"[<>=!~;\[]", line, maxsplit=1)[0].strip()
            if name:
                names.append(name)
        if names:
            found["python"] = sorted(set(names))
    package_json = contents.get("package.json")
    if package_json:
        try:
            parsed = json.loads(package_json)
        except ValueError:
            parsed = {}
        names = []
        for key in ("dependencies", "devDependencies"):
            block = parsed.get(key)
            if isinstance(block, dict):
                names.extend(str(name) for name in block)
        if names:
            found["node"] = sorted(set(names))
    pyproject = contents.get("pyproject.toml")
    if pyproject:
        names = []
        in_deps = False
        for line in pyproject.splitlines():
            stripped = line.strip()
            if stripped.startswith("dependencies"):
                in_deps = True
                continue
            if in_deps:
                match = re.match(r'"([A-Za-z0-9_.\-]+)', stripped)
                if match:
                    names.append(match.group(1))
                if stripped.startswith("]"):
                    in_deps = False
        if names:
            found.setdefault("python", [])
            found["python"] = sorted(set(found["python"]) | set(names))
    return found


def _frameworks(dependencies: dict[str, list[str]]) -> list[str]:
    declared = {name.lower() for names in dependencies.values() for name in names}
    return sorted(name for name in _KNOWN_FRAMEWORKS if name in declared)


def build_project_dna(
    store: TaskStore,
    *,
    owner_user_id: str,
    project_id: str,
    repo: IngestedRepo | None,
    source_task_id: str | None = None,
) -> dict[str, Any]:
    """Assemble the DNA record from the index + the task ledger."""
    dna: dict[str, Any] = {"version": DNA_VERSION, "updated_at": _now_iso()}
    if repo is not None:
        inspection, contents = planner_module.inspect_repository(repo)
        modules: Counter[str] = Counter()
        for path in contents:
            top = path.split("/", 1)[0] if "/" in path else "(root)"
            modules[top] += 1
        dna["architecture"] = _section(
            {
                "file_count": inspection.file_count,
                "chunk_count": inspection.chunk_count,
                "total_bytes": inspection.total_bytes,
                "top_level_modules": [
                    {"name": name, "files": count}
                    for name, count in modules.most_common(12)
                ],
            },
            source="repository index",
            confidence="derived",
        )
        dna["languages"] = _section(
            list(inspection.languages), source="repository index", confidence="fact"
        )
        dependencies = _dependency_names(contents)
        dna["dependencies"] = _section(
            dependencies, source="dependency manifests", confidence="fact"
        )
        dna["frameworks"] = _section(
            _frameworks(dependencies),
            source="dependency manifests",
            confidence="fact",
        )
        # Architecture Intelligence (Rev 2.0 Capability 1): when a
        # graph snapshot exists for this project, the architecture
        # section is sourced from it — real module structure,
        # coupling and cycles replace the top-level census. The
        # record's shape does not change; only this section's
        # content, source and confidence improve.
        snapshot = None
        getter = getattr(store, "get_latest_architecture_snapshot", None)
        if getter is not None:
            try:
                snapshot = getter(owner_user_id, project_id)
            except Exception:  # noqa: BLE001 - DNA must not fail on graph reads
                snapshot = None
        if snapshot is not None:
            graph = snapshot.summary()
            census = dna["architecture"]["values"]
            dna["architecture"] = _section(
                {
                    **census,
                    "modules": graph.get("modules") or [],
                    "entry_points": graph.get("entry_points") or [],
                    "circular_dependencies": graph.get("circular_dependencies") or [],
                    "tightly_coupled_modules": graph.get("tightly_coupled_modules") or [],
                    "dependency_edges": {
                        "total": graph.get("edge_count"),
                        "confirmed": graph.get("confirmed_edges"),
                        "inferred": graph.get("inferred_edges"),
                    },
                    "external_dependencies": graph.get("external_dependencies") or [],
                    "snapshot_version": snapshot.version,
                },
                source=f"architecture graph (scan v{snapshot.version})",
                confidence="derived",
            )
        paths = set(contents)
        dna["conventions"] = _section(
            {
                "has_tests": any(
                    p.rsplit("/", 1)[-1].startswith("test_") or "/tests/" in f"/{p}"
                    for p in paths
                ),
                "has_readme": any(
                    p.rsplit("/", 1)[-1].lower().startswith("readme") for p in paths
                ),
                "has_ci": any(p.startswith(".github/workflows/") for p in paths),
                "config_files": sorted(
                    name
                    for name in _LINTER_CONFIGS
                    if any(p.rsplit("/", 1)[-1] == name for p in paths)
                ),
            },
            source="repository index",
            confidence="inferred",
        )
    tasks, _total = store.list_tasks(
        owner_user_id, project_id=project_id, limit=25, offset=0
    )
    known_issues: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    for task in tasks:
        if task.status == "failed":
            known_issues.append(
                {
                    "task_id": task.id,
                    "kind": "task_failed",
                    "detail": (task.failure_reason or "failed")[:200],
                }
            )
        for run in store.list_test_runs(owner_user_id, task.id):
            if run.status in ("failed", "error"):
                known_issues.append(
                    {
                        "task_id": task.id,
                        "kind": "test_run_failed",
                        "detail": f"{run.command} -> {run.status}"[:200],
                    }
                )
        if task.status == "completed" and task.current_plan_id:
            plan = store.get_plan(owner_user_id, task.current_plan_id)
            if plan is not None:
                decisions.append(
                    {
                        "task_id": task.id,
                        "task": task.description[:160],
                        "plan_summary": str(plan.plan_data().get("summary") or "")[:300],
                    }
                )
    dna["known_issues"] = _section(
        known_issues[:10], source="task ledger", confidence="fact"
    )
    dna["decisions"] = _section(
        decisions[:10], source="completed task plans", confidence="fact"
    )
    redacted: dict[str, Any] = redact_value(dna)
    return redacted


def refresh_project_dna(
    store: TaskStore,
    *,
    owner_user_id: str,
    project_id: str,
    repo: IngestedRepo | None,
    source_task_id: str | None = None,
) -> MemoryRecord | None:
    """Rebuild + persist the DNA record. Best-effort by design: a DNA
    failure must never fail the ingest/task operation that triggered
    it, so callers may invoke this fire-and-forget — but the refresh
    itself either persists a complete record or logs and returns
    None; it never writes a partial profile."""
    try:
        dna = build_project_dna(
            store,
            owner_user_id=owner_user_id,
            project_id=project_id,
            repo=repo,
            source_task_id=source_task_id,
        )
        now = _now_iso()
        return store.upsert_memory_record(
            {
                "id": str(uuid.uuid4()),
                "project_id": project_id,
                "owner_user_id": owner_user_id,
                "category": DNA_CATEGORY,
                "content": json.dumps(dna, sort_keys=True),
                "source_task_id": source_task_id,
                "created_at": now,
                "updated_at": now,
            }
        )
    except Exception as exc:  # noqa: BLE001 - DNA is an accelerator, not a gate
        log.warning(
            "project_dna_refresh_failed", project_id=project_id, error=repr(exc)
        )
        return None


__all__ = [
    "DNA_CATEGORY",
    "DNA_VERSION",
    "build_project_dna",
    "refresh_project_dna",
]
