"""Architecture scan service (Rev 2.0 Capability 1, T2/T3).

Runs one architecture scan for a project's linked repository and
persists it as a versioned snapshot: the pure analysis lives in
:mod:`packages.code_intelligence.architecture`; this module is the
bridge to the task store — it reconstructs the previous snapshot's
per-file facts (so the scan can carry unchanged files over without
re-parsing them), writes the new snapshot + symbol + edge rows as
one atomic bundle, records the audit event, refreshes Project DNA
(whose architecture section now reads the graph), and drives the
DB-backed scan job row (``architecture_jobs``) through its states.

Scans are P0 read-only analysis: they never modify the repository,
never need an approval, and a failed scan marks the job failed with
the error — it never fabricates a snapshot.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import structlog
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.task_store import (
    ArchitectureSnapshotRecord,
    ProjectRecord,
    RepositoryLinkRecord,
    TaskStore,
)

from packages.agent_engine import audit as audit_writer
from packages.agent_engine import dna as dna_module
from packages.code_intelligence.architecture import PreviousFile, scan_repository
from packages.code_intelligence.parsers import FileFacts, ImportFact, SymbolFact

log = structlog.get_logger(__name__)


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _previous_files(
    store: TaskStore, snapshot: ArchitectureSnapshotRecord
) -> dict[str, PreviousFile]:
    """Rebuild path → PreviousFile from a stored snapshot.

    Symbols come back from ``code_symbols``; imports and parse state
    from the snapshot's per-file facts cache.
    """
    symbols, _total = store.list_code_symbols(
        snapshot.owner_user_id, snapshot.id, limit=1_000_000
    )
    by_path: dict[str, list[SymbolFact]] = {}
    for symbol in symbols:
        by_path.setdefault(symbol.file_path, []).append(
            SymbolFact(
                name=symbol.name,
                qualified_name=symbol.qualified_name,
                kind=symbol.kind,
                signature=symbol.signature,
                start_line=symbol.start_line,
                end_line=symbol.end_line,
                parent_name=symbol.parent_name,
            )
        )
    previous: dict[str, PreviousFile] = {}
    for path, entry in snapshot.file_facts().items():
        if not isinstance(entry, dict):
            continue
        digest = str(entry.get("hash") or "")
        if entry.get("parse_status") == "unsupported" or not entry.get("language"):
            previous[path] = PreviousFile(content_hash=digest, facts=None)
            continue
        imports = tuple(
            ImportFact(
                module=str(item.get("module") or ""),
                names=tuple(str(n) for n in item.get("names") or ()),
                level=int(item.get("level") or 0),
            )
            for item in entry.get("imports") or ()
            if isinstance(item, dict)
        )
        previous[path] = PreviousFile(
            content_hash=digest,
            facts=FileFacts(
                language=str(entry["language"]),
                parse_status=str(entry.get("parse_status") or "ok"),
                symbols=tuple(by_path.get(path, ())),
                imports=imports,
                has_main_guard=bool(entry.get("has_main_guard")),
            ),
        )
    return previous


def _file_facts_payload(outcome: Any) -> dict[str, Any]:
    from packages.code_intelligence.parsers import language_for_path

    payload: dict[str, Any] = {}
    for path, record in outcome.files.items():
        payload[path] = {
            "hash": record.content_hash,
            "language": language_for_path(path),
            "parse_status": record.parse_status,
            "has_main_guard": record.has_main_guard,
            "imports": [
                {"module": imp.module, "names": list(imp.names), "level": imp.level}
                for imp in record.imports
            ],
        }
    return payload


def planner_architecture_summary(snapshot: ArchitectureSnapshotRecord) -> str:
    """Compact structural summary for planner context (T3): the
    graph facts a planner needs — modules, coupling, cycles, entry
    points — without the full edge list."""
    summary = snapshot.summary()
    modules = summary.get("modules") or []
    top_modules = sorted(
        (m for m in modules if isinstance(m, dict)),
        key=lambda m: -(int(m.get("fan_in", 0)) + int(m.get("fan_out", 0))),
    )[:15]
    compact = {
        "snapshot_version": snapshot.version,
        "languages": summary.get("languages"),
        "frameworks": summary.get("frameworks"),
        "entry_points": summary.get("entry_points"),
        "file_count": summary.get("file_count"),
        "symbol_count": summary.get("symbol_count"),
        "modules": [
            {
                "name": m.get("name"),
                "files": m.get("files"),
                "fan_in": m.get("fan_in"),
                "fan_out": m.get("fan_out"),
            }
            for m in top_modules
        ],
        "tightly_coupled_modules": summary.get("tightly_coupled_modules"),
        "circular_dependencies": summary.get("circular_dependencies"),
        "external_dependencies": summary.get("external_dependencies"),
    }
    return json.dumps(compact, sort_keys=True)


def _error_text(exc: BaseException) -> str:
    """A failure message that is never empty: some exceptions
    (timeouts, driver errors) stringify to ``""``, which is how the
    2026-12-09 sweep found failed jobs carrying an empty error."""
    text = str(exc).strip() or repr(exc).strip() or type(exc).__name__
    return text[:500]


def run_scan(
    store: TaskStore,
    *,
    owner_user_id: str,
    project: ProjectRecord,
    link: RepositoryLinkRecord,
    repo: IngestedRepo,
    job_id: str,
) -> ArchitectureSnapshotRecord | None:
    """Execute one scan job end to end. Returns the snapshot, or
    None after marking the job failed (the error is on the job row
    and in the log — never a fabricated snapshot).

    Bookkeeping contract: the snapshot bundle commits in its own
    transaction, so the job is marked ``completed`` (with
    ``snapshot_id``) immediately after the bundle lands — BEFORE any
    post-scan step. Audit recording and the Project DNA refresh are
    best-effort follow-ups: a failure in either is logged but can
    never flip a scan whose snapshot is already served to
    ``failed`` (the pre-fix lifecycle did exactly that, and the
    failure update also dropped ``snapshot_id``). The failure path
    additionally recovers from caller-side DB timeouts: the
    persistence backend's per-call timeout raises on the caller
    while the write commits on the backend loop, so a snapshot
    that exists under this scan's pre-generated id means the scan
    succeeded, whatever the bundle call reported."""
    store.update_architecture_job(job_id, {"status": "running", "error": None})
    snapshot: ArchitectureSnapshotRecord | None = None
    # Generated up front so the failure path can check whether this
    # scan's snapshot landed even when the bundle call itself raised
    # (see the recovery in the except block below).
    snapshot_id = str(uuid.uuid4())
    try:
        previous_snapshot = store.get_latest_architecture_snapshot(
            owner_user_id, project.id, link.id
        )
        previous = (
            _previous_files(store, previous_snapshot)
            if previous_snapshot is not None
            else None
        )
        outcome = scan_repository(repo.root, previous=previous)
        now = _now_iso()
        snapshot_values: dict[str, Any] = {
            "id": snapshot_id,
            "project_id": project.id,
            "link_id": link.id,
            "owner_user_id": owner_user_id,
            "repo_id": link.repo_id,
            "version": store.next_snapshot_version(project.id, link.id),
            "repo_state_hash": outcome.repo_state_hash,
            "status": "ready",
            "summary_json": json.dumps(outcome.summary, sort_keys=True),
            "file_facts_json": json.dumps(
                _file_facts_payload(outcome), sort_keys=True
            ),
            "file_count": len(outcome.files),
            "symbol_count": sum(len(r.symbols) for r in outcome.files.values()),
            "edge_count": len(outcome.edges),
            "created_at": now,
            "updated_at": now,
        }
        symbol_rows: list[dict[str, Any]] = []
        for record in outcome.files.values():
            for symbol in record.symbols:
                symbol_rows.append(
                    {
                        "id": str(uuid.uuid4()),
                        "snapshot_id": snapshot_id,
                        "project_id": project.id,
                        "owner_user_id": owner_user_id,
                        "file_path": record.path,
                        "name": symbol.name,
                        "qualified_name": symbol.qualified_name,
                        "kind": symbol.kind,
                        "signature": symbol.signature,
                        "start_line": symbol.start_line,
                        "end_line": symbol.end_line,
                        "parent_name": symbol.parent_name,
                        "created_at": now,
                    }
                )
        edge_rows: list[dict[str, Any]] = [
            {
                "id": str(uuid.uuid4()),
                "snapshot_id": snapshot_id,
                "project_id": project.id,
                "owner_user_id": owner_user_id,
                "source_path": edge.source_path,
                "target_path": edge.target_path,
                "kind": edge.kind,
                "confidence": edge.confidence,
                "is_external": 1 if edge.external else 0,
                "created_at": now,
            }
            for edge in outcome.edges
        ]
        snapshot = store.create_architecture_snapshot_bundle(
            snapshot=snapshot_values, symbols=symbol_rows, edges=edge_rows
        )
        # The snapshot is committed and servable from this point:
        # finalise the job FIRST, with the snapshot id, so no later
        # step can misreport this scan as failed.
        store.update_architecture_job(
            job_id,
            {"status": "completed", "snapshot_id": snapshot.id, "error": None},
        )
    except Exception as exc:  # noqa: BLE001 - the job row carries the failure
        # Caller-side timeout recovery: the persistence backend
        # bounds each DB call with a timeout on the CALLER's side
        # (PersistenceBackend._call), but the coroutine keeps
        # running on the backend loop and commits anyway. A slow
        # bundle therefore raises TimeoutError here — an exception
        # whose str() is empty, which is exactly how the 2026-12-09
        # sweep found jobs "failed" with an empty error and NULL
        # snapshot_id while their snapshot was already served. If
        # this scan's snapshot row exists, the scan SUCCEEDED:
        # finalise the job as completed and carry on.
        recovered: ArchitectureSnapshotRecord | None = None
        # On a caller-side timeout the backend coroutine is usually
        # still running and commits seconds-to-a-minute later, so
        # poll for the snapshot over a window before believing the
        # failure; for any other error a couple of quick checks
        # suffice (e.g. the bundle's own read-back timed out after
        # its insert had already landed).
        deadline = 120.0 if isinstance(exc, TimeoutError) else 10.0
        waited = 0.0
        while True:
            try:
                recovered = store.get_architecture_snapshot(
                    owner_user_id, snapshot_id
                )
            except Exception:  # noqa: BLE001 - DB still slow; keep polling
                recovered = None
            if recovered is not None or waited >= deadline:
                break
            time.sleep(5.0)
            waited += 5.0
        if recovered is not None:
            snapshot = recovered
            log.warning(
                "architecture_scan_recovered_after_error",
                project_id=project.id,
                job_id=job_id,
                snapshot_id=snapshot.id,
                error=repr(exc),
            )
            try:
                store.update_architecture_job(
                    job_id,
                    {
                        "status": "completed",
                        "snapshot_id": snapshot.id,
                        "error": None,
                    },
                )
            except Exception:  # noqa: BLE001 - snapshot stands regardless
                log.warning(
                    "architecture_scan_completion_unrecorded",
                    project_id=project.id,
                    job_id=job_id,
                    snapshot_id=snapshot.id,
                )
        else:
            log.warning(
                "architecture_scan_failed",
                project_id=project.id,
                job_id=job_id,
                error=repr(exc),
            )
            failure: dict[str, Any] = {
                "status": "failed",
                "error": _error_text(exc),
            }
            if snapshot is not None:
                # The snapshot bundle landed before the failure (e.g.
                # the completion update itself failed): record which
                # snapshot the scan produced rather than leaving NULL.
                failure["snapshot_id"] = snapshot.id
            try:
                store.update_architecture_job(job_id, failure)
            except Exception:  # noqa: BLE001 - never mask the real scan error
                log.warning(
                    "architecture_scan_failure_unrecorded",
                    project_id=project.id,
                    job_id=job_id,
                    error=repr(exc),
                )
            return None
    # Post-completion steps are best-effort: neither may touch the
    # job's terminal state now that the snapshot is served.
    try:
        audit_writer.record_event(
            store,
            owner_user_id=owner_user_id,
            project_id=project.id,
            event_type="architecture.scanned",
            actor="system",
            payload={
                "snapshot_id": snapshot.id,
                "version": snapshot.version,
                "link_id": link.id,
                "repo_id": link.repo_id,
                "repo_state_hash": outcome.repo_state_hash,
                "files_reparsed": outcome.files_reparsed,
                "files_carried": outcome.files_carried,
                "symbol_count": snapshot.symbol_count,
                "edge_count": snapshot.edge_count,
            },
        )
    except Exception as exc:  # noqa: BLE001 - audit loss must not fail a scan
        log.warning(
            "architecture_scan_audit_failed",
            project_id=project.id,
            job_id=job_id,
            error=repr(exc),
        )
    try:
        # Project DNA's architecture section reads the graph from the
        # latest snapshot; refresh is best-effort by DNA's own design.
        dna_module.refresh_project_dna(
            store, owner_user_id=owner_user_id, project_id=project.id, repo=repo
        )
    except Exception as exc:  # noqa: BLE001 - DNA loss must not fail a scan
        log.warning(
            "architecture_scan_dna_failed",
            project_id=project.id,
            job_id=job_id,
            error=repr(exc),
        )
    log.info(
        "architecture_scan_completed",
        project_id=project.id,
        snapshot_id=snapshot.id,
        version=snapshot.version,
        files_reparsed=outcome.files_reparsed,
        files_carried=outcome.files_carried,
    )
    return snapshot


__all__ = ["planner_architecture_summary", "run_scan"]
