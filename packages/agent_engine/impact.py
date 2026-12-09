"""Change Impact Analysis (Rev 2.0 Capability 5, T10).

Given a set of proposed changes (file paths and/or symbols — from a
plan's FileChanges, or an ad-hoc what-if set), compute the blast
radius PURELY from the stored architecture dependency graph:

- direct dependents (files with a dependency edge INTO a changed
  file — 1 hop),
- indirect dependents (2 hops),
- affected modules,
- affected tests (test files that depend on a changed file via graph
  edges, plus path/naming-convention matches where graph edges are
  absent — every hit is labelled with the evidence type that found
  it),
- cycle involvement (a changed file sits in a dependency cycle
  recorded in the snapshot summary, or imports itself).

Every reported item carries its evidence — the edge or the naming
convention that implicates it. A changed file with no graph edges is
reported as having NO graph evidence; impact is never invented. The
risk summary is a heuristic derived from the counts and is labelled
as such: "heuristic, not a guarantee".

The pure core (:func:`analyze_impact`) takes plain data so it is
unit-testable without a store; :func:`run_impact_analysis` is the
bridge to the task store (latest snapshot → edges/symbols → report
row + audit event), mirroring ``architecture_service``.
"""

from __future__ import annotations

import posixpath
import uuid
from typing import Any

import structlog
from apps.api.core.task_store import (
    ImpactReportRecord,
    ProjectRecord,
    TaskStore,
)

from packages.agent_engine import audit as audit_writer
from packages.code_intelligence.architecture import module_of

log = structlog.get_logger(__name__)

HEURISTIC_LABEL = "heuristic, not a guarantee"

_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__", "spec", "specs", "testing"})
_TEST_SUFFIXES = (".test.ts", ".test.tsx", ".test.js", ".test.jsx", ".test.mjs",
                  ".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx")


def is_test_file(path: str) -> bool:
    """Path/naming-convention test detection (no content reading)."""
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    if any(part in _TEST_DIR_NAMES for part in parts[:-1]):
        return True
    base = parts[-1] if parts else path
    if base.startswith("test_") and base.endswith(".py"):
        return True
    if base.endswith("_test.py") or base.endswith("_test.go"):
        return True
    if base.endswith(_TEST_SUFFIXES):
        return True
    return base.startswith("Test") and base.endswith(".java")


def _test_candidates_for(path: str) -> list[tuple[str, str]]:
    """(candidate test path, convention label) pairs for one source
    file, per language naming conventions."""
    directory = posixpath.dirname(path)
    base = posixpath.basename(path)
    stem, ext = posixpath.splitext(base)
    candidates: list[tuple[str, str]] = []
    if ext == ".py":
        for name in (f"test_{stem}.py", f"{stem}_test.py"):
            candidates.append((posixpath.join(directory, name) if directory else name,
                               f"same-directory {name.replace(stem, '<stem>')}"))
            candidates.append((posixpath.join("tests", name),
                               f"tests/ {name.replace(stem, '<stem>')}"))
            if directory:
                candidates.append((posixpath.join("tests", directory, name),
                                   "tests/<module path> test file"))
    elif ext in (".ts", ".tsx", ".js", ".jsx", ".mjs"):
        for suffix in (".test", ".spec"):
            name = f"{stem}{suffix}{ext}"
            candidates.append((posixpath.join(directory, name) if directory else name,
                               f"same-directory *{suffix}*"))
            candidates.append((posixpath.join(directory, "__tests__", name) if directory
                               else posixpath.join("__tests__", name),
                               "__tests__/ colocated test"))
    elif ext == ".go":
        name = f"{stem}_test.go"
        candidates.append((posixpath.join(directory, name) if directory else name,
                           "same-directory *_test.go"))
    return candidates


def analyze_impact(
    *,
    changed_files: list[str],
    changed_symbols: list[str],
    edges: list[dict[str, Any]],
    symbols: list[dict[str, Any]],
    all_files: list[str],
    cycles: list[dict[str, Any]],
    snapshot_id: str | None = None,
    snapshot_version: int | None = None,
) -> dict[str, Any]:
    """Compute the impact report from graph facts. Pure: no I/O.

    ``edges`` are internal dependency edges as dicts with
    source_path / target_path / kind / confidence (an edge A→B means
    "A depends on B", so dependents of B are the sources pointing at
    it). ``cycles`` is the snapshot summary's circular_dependencies
    list ([{scope, members}]).
    """
    file_set = set(all_files)

    # --- resolve the changed set (files + symbols → files) ---------
    resolved: dict[str, dict[str, Any]] = {}
    unknown_files: list[str] = []
    unresolved_symbols: list[str] = []
    for path in changed_files:
        if path in file_set:
            resolved.setdefault(path, {"path": path, "via": "input_file"})
        else:
            unknown_files.append(path)
    for name in changed_symbols:
        matches = [
            s for s in symbols
            if s.get("qualified_name") == name or s.get("name") == name
        ]
        if not matches:
            unresolved_symbols.append(name)
            continue
        for match in matches:
            path = str(match.get("file_path") or "")
            if path and path in file_set:
                resolved.setdefault(
                    path,
                    {
                        "path": path,
                        "via": "symbol",
                        "symbol": match.get("qualified_name") or name,
                    },
                )
    changed = sorted(resolved)

    # --- reverse adjacency over internal edges ----------------------
    incoming: dict[str, list[dict[str, Any]]] = {}
    outgoing: dict[str, list[dict[str, Any]]] = {}
    for edge in edges:
        source = str(edge.get("source_path") or "")
        target = str(edge.get("target_path") or "")
        if not source or not target:
            continue
        view = {
            "source": source,
            "target": target,
            "kind": str(edge.get("kind") or "imports"),
            "confidence": str(edge.get("confidence") or "confirmed"),
        }
        incoming.setdefault(target, []).append(view)
        outgoing.setdefault(source, []).append(view)

    def _edge_evidence(changed_file: str, edge: dict[str, Any]) -> dict[str, Any]:
        return {"changed_file": changed_file, "edge": edge}

    direct: dict[str, dict[str, Any]] = {}
    for path in changed:
        for edge in incoming.get(path, []):
            dependent = edge["source"]
            if dependent in changed:
                continue
            entry = direct.setdefault(
                dependent, {"path": dependent, "evidence": []}
            )
            entry["evidence"].append(_edge_evidence(path, edge))

    indirect: dict[str, dict[str, Any]] = {}
    for via_path, via_entry in direct.items():
        for edge in incoming.get(via_path, []):
            dependent = edge["source"]
            if dependent in changed or dependent in direct:
                continue
            entry = indirect.setdefault(
                dependent, {"path": dependent, "evidence": []}
            )
            # The full 2-hop chain as evidence: dependent → via →
            # changed file (the via→changed edge is in via's evidence).
            via_edges = [
                e["edge"] for e in via_entry["evidence"]
                if e["edge"]["source"] == via_path
            ]
            entry["evidence"].append(
                {
                    "changed_file": via_edges[0]["target"] if via_edges else None,
                    "via": via_path,
                    "edge": edge,
                    "via_edge": via_edges[0] if via_edges else None,
                }
            )

    # --- affected modules -------------------------------------------
    module_members: dict[str, dict[str, Any]] = {}

    def _module_add(path: str, role: str) -> None:
        module = module_of(path)
        entry = module_members.setdefault(
            module, {"module": module, "changed_files": [], "dependent_files": []}
        )
        key = "changed_files" if role == "changed" else "dependent_files"
        if path not in entry[key]:
            entry[key].append(path)

    for path in changed:
        _module_add(path, "changed")
    for path in list(direct) + list(indirect):
        _module_add(path, "dependent")
    affected_modules = [
        module_members[name] for name in sorted(module_members)
        if module_members[name]["dependent_files"] or module_members[name]["changed_files"]
    ]

    # --- affected tests ----------------------------------------------
    tests: dict[str, dict[str, Any]] = {}

    def _test_add(path: str, evidence_type: str, evidence: dict[str, Any]) -> None:
        entry = tests.setdefault(
            path, {"path": path, "evidence_type": evidence_type, "evidence": []}
        )
        # A graph edge outranks a naming convention for the same test.
        if evidence_type == "dependency_edge":
            entry["evidence_type"] = "dependency_edge"
        entry["evidence"].append(evidence)

    for source_map in (direct, indirect):
        for path, item in source_map.items():
            if is_test_file(path):
                for ev in item["evidence"]:
                    _test_add(path, "dependency_edge", ev)
    for path in changed:
        for candidate, convention in _test_candidates_for(path):
            if candidate in file_set and candidate not in changed and is_test_file(candidate):
                if candidate in tests and tests[candidate]["evidence_type"] == "dependency_edge":
                    continue
                _test_add(
                    candidate,
                    "naming_convention",
                    {"changed_file": path, "convention": convention,
                     "matched_path": candidate},
                )
    affected_tests = [tests[name] for name in sorted(tests)]

    # --- cycle involvement -------------------------------------------
    cycle_hits: list[dict[str, Any]] = []
    for cycle in cycles:
        if not isinstance(cycle, dict) or cycle.get("scope") != "file":
            continue
        members = [str(m) for m in cycle.get("members") or []]
        involved = [m for m in members if m in changed]
        if involved:
            cycle_hits.append(
                {
                    "changed_files": involved,
                    "cycle_members": members,
                    "evidence_type": "snapshot_cycle",
                    "evidence": "file appears in a circular-dependency component "
                                "recorded in the architecture snapshot summary",
                }
            )
    for path in changed:
        for edge in outgoing.get(path, []):
            if edge["target"] == path:
                cycle_hits.append(
                    {
                        "changed_files": [path],
                        "cycle_members": [path],
                        "evidence_type": "self_import_edge",
                        "evidence": "the file has a dependency edge onto itself",
                    }
                )

    # --- changed files with no graph evidence -------------------------
    no_evidence = [
        path for path in changed
        if not incoming.get(path) and not outgoing.get(path)
    ]

    # --- risk summary (heuristic) --------------------------------------
    direct_count = len(direct)
    indirect_count = len(indirect)
    test_count = len(affected_tests)
    cycle_count = len(cycle_hits)
    score = 2 * direct_count + indirect_count + test_count + 5 * cycle_count
    if cycle_count > 0 or score >= 12:
        level = "high"
    elif score >= 4:
        level = "moderate"
    else:
        level = "low"
    factors = [
        f"{direct_count} direct dependent(s) (1 hop, weight 2 each)",
        f"{indirect_count} indirect dependent(s) (2 hops, weight 1 each)",
        f"{test_count} affected test file(s) (weight 1 each)",
        f"{cycle_count} dependency cycle involvement(s) (weight 5 each)",
    ]
    if no_evidence:
        factors.append(
            f"{len(no_evidence)} changed file(s) have no dependency edges in the "
            "graph — their impact is unknown, not zero"
        )
    if unknown_files:
        factors.append(
            f"{len(unknown_files)} input file(s) are not in the latest snapshot "
            "and could not be analysed"
        )

    return {
        "snapshot_id": snapshot_id,
        "snapshot_version": snapshot_version,
        "changed_files": [resolved[path] for path in changed],
        "unknown_files": unknown_files,
        "unresolved_symbols": unresolved_symbols,
        "direct_dependents": [direct[name] for name in sorted(direct)],
        "indirect_dependents": [indirect[name] for name in sorted(indirect)],
        "affected_modules": affected_modules,
        "affected_tests": affected_tests,
        "cycles": cycle_hits,
        "files_without_graph_evidence": no_evidence,
        "graph_coverage": {
            "files_in_snapshot": len(file_set),
            "edges_considered": sum(len(v) for v in incoming.values()),
        },
        "risk": {
            "level": level,
            "score": score,
            "label": HEURISTIC_LABEL,
            "factors": factors,
        },
        "disclaimer": (
            "This report is computed only from the stored dependency graph. "
            "The risk level is a heuristic derived from graph counts "
            "(dependents, affected tests, cycle involvement) — "
            "heuristic, not a guarantee. Files with no graph edges have "
            "unknown impact, not zero impact."
        ),
    }


def run_impact_analysis(
    store: TaskStore,
    *,
    owner_user_id: str,
    project: ProjectRecord,
    changed_files: list[str],
    changed_symbols: list[str] | None = None,
    task_id: str | None = None,
    plan_id: str | None = None,
) -> ImpactReportRecord | None:
    """Analyse against the project's latest architecture snapshot and
    persist the report (+ audit event). Returns None when the project
    has no snapshot — impact is never computed without a graph."""
    snapshot = store.get_latest_architecture_snapshot(owner_user_id, project.id)
    if snapshot is None:
        return None
    edges = [
        {
            "source_path": e.source_path,
            "target_path": e.target_path,
            "kind": e.kind,
            "confidence": e.confidence,
            "is_external": e.is_external,
        }
        for e in store.list_dependency_edges(owner_user_id, snapshot.id)
        if not e.is_external
    ]
    symbol_records, _total = store.list_code_symbols(
        owner_user_id, snapshot.id, limit=1_000_000
    )
    symbols = [
        {
            "file_path": s.file_path,
            "name": s.name,
            "qualified_name": s.qualified_name,
            "kind": s.kind,
        }
        for s in symbol_records
    ]
    summary = snapshot.summary()
    cycles = summary.get("circular_dependencies") or []
    report = analyze_impact(
        changed_files=list(changed_files),
        changed_symbols=list(changed_symbols or []),
        edges=edges,
        symbols=symbols,
        all_files=sorted(snapshot.file_facts()),
        cycles=[c for c in cycles if isinstance(c, dict)],
        snapshot_id=snapshot.id,
        snapshot_version=snapshot.version,
    )
    from datetime import UTC, datetime

    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    input_payload = {
        "files": list(changed_files),
        "symbols": list(changed_symbols or []),
    }
    record = store.create_impact_report(
        {
            "id": str(uuid.uuid4()),
            "project_id": project.id,
            "owner_user_id": owner_user_id,
            "task_id": task_id,
            "plan_id": plan_id,
            "snapshot_id": snapshot.id,
            "input_json": _canonical(input_payload),
            "report_json": _canonical(report),
            "created_at": now,
        }
    )
    audit_writer.record_event(
        store,
        owner_user_id=owner_user_id,
        project_id=project.id,
        task_id=task_id,
        plan_id=plan_id,
        event_type="impact.analyzed",
        actor="user",
        payload={
            "impact_report_id": record.id,
            "snapshot_id": snapshot.id,
            "snapshot_version": snapshot.version,
            "changed_files": len(report["changed_files"]),
            "direct_dependents": len(report["direct_dependents"]),
            "indirect_dependents": len(report["indirect_dependents"]),
            "affected_tests": len(report["affected_tests"]),
            "cycles": len(report["cycles"]),
            "risk_level": report["risk"]["level"],
        },
    )
    log.info(
        "impact_analysis_completed",
        project_id=project.id,
        impact_report_id=record.id,
        risk_level=report["risk"]["level"],
    )
    return record


def _canonical(payload: Any) -> str:
    import json

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


__all__ = ["HEURISTIC_LABEL", "analyze_impact", "is_test_file", "run_impact_analysis"]
