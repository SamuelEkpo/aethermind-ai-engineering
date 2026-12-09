"""Phase 1 task-lifecycle store: projects, sessions, tasks, plans,
approvals, tool executions, file changes, test runs, audit events.

Implements the data model of Technical Spec V3 §3 on top of the same
backends as :mod:`apps.api.core.persistence` (its ``_metadata``, its
in-memory fallback, its database backend), so the new tables are
created by the same ``create_all`` path today and by Alembic
migrations (``0002``/``0003``) under the migration regime.

Design rules (Spec V3 §3, §5, §9.6):

- Every tenant row carries ``owner_user_id``; accessors always scope
  by owner, so cross-owner reads are impossible at this layer.
- State transitions that the spec binds to an audit event happen in
  composite store operations: the row update and the ``audit_events``
  insert commit together (one DB transaction, or the memory backend's
  lock) — a transition whose event write fails does not commit.
- ``audit_events`` is append-only: this module exposes insert/select
  for it and no update/delete path. Its entity references are by
  indexed value, not foreign keys, so evidence survives deletion of
  the entities it describes (Spec V3 §3.4). For the same reason (and
  to avoid a circular DDL dependency), ``tasks.current_plan_id`` is an
  indexed value reference enforced by these accessors, not a declared
  FK; every other reference in §3.2 is a real foreign key.
"""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar, cast

import structlog
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    select,
    text,
    update,
)

from apps.api.core.persistence import _metadata, _now_iso

log = structlog.get_logger(__name__)


def _canonical(payload: Any) -> str:
    """Canonical JSON (sorted keys) — the house style for JSON columns."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


# ---------------------------------------------------------------------------
# Tables (Spec V3 §3.2 / §3.4) — registered on persistence's metadata
# ---------------------------------------------------------------------------

projects_table = Table(
    "projects",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False, index=True),
    Column("name", String(120), nullable=False),
    Column("description", Text, nullable=True),
    Column("default_runtime", String(32), nullable=False, default="cloud"),
    Column("status", String(16), nullable=False, default="active"),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

project_repositories_table = Table(
    "project_repositories",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False, index=True),
    Column("customer_id", String(64), nullable=False),
    Column("repo_id", String(32), nullable=False),
    Column("provider", String(16), nullable=False),
    Column("git_url", Text, nullable=False),
    Column("default_branch", String(120), nullable=True),
    Column("created_at", String(40), nullable=False),
    Index(
        "uq_project_repositories_link",
        "project_id",
        "customer_id",
        "repo_id",
        unique=True,
    ),
)

sessions_table = Table(
    "sessions",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False, index=True),
    Column("title", String(160), nullable=True),
    Column("status", String(16), nullable=False, default="open"),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

tasks_table = Table(
    "tasks",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "session_id",
        String(36),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "repository_id",
        String(36),
        ForeignKey("project_repositories.id"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False, index=True),
    Column("description", Text, nullable=False),
    # Phase 2: "feature" (the Phase 1 flow) or "debug" (Autonomous
    # Debugging Lab — the description carries the error report).
    Column("kind", String(16), nullable=False, default="feature"),
    Column("status", String(24), nullable=False, index=True),
    # Value reference (not a declared FK — see module docstring).
    Column("current_plan_id", String(36), nullable=True, index=True),
    Column("failure_reason", Text, nullable=True),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

plans_table = Table(
    "plans",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "task_id",
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("status", String(20), nullable=False),
    Column("plan_json", Text, nullable=False),
    Column("action_set_hash", String(64), nullable=False),
    Column("model_provider", String(64), nullable=True),
    Column("model_id", String(64), nullable=True),
    Column("supersedes_plan_id", String(36), ForeignKey("plans.id"), nullable=True),
    Column("created_at", String(40), nullable=False),
    Index("uq_plans_task_version", "task_id", "version", unique=True),
)

approvals_table = Table(
    "approvals",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "plan_id",
        String(36),
        ForeignKey("plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "task_id",
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("action_set_hash", String(64), nullable=False),
    Column("status", String(16), nullable=False),
    Column("decided_by_user_id", String(36), ForeignKey("users.id"), nullable=True),
    Column("decision_note", Text, nullable=True),
    Column("requested_at", String(40), nullable=False),
    Column("expires_at", String(40), nullable=False),
    Column("decided_at", String(40), nullable=True),
    Column("consumed_at", String(40), nullable=True),
    Index(
        "uq_approvals_one_pending",
        "plan_id",
        unique=True,
        sqlite_where=text("status = 'pending'"),
        postgresql_where=text("status = 'pending'"),
    ),
)

tool_executions_table = Table(
    "tool_executions",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "task_id",
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("plan_id", String(36), ForeignKey("plans.id"), nullable=False),
    Column("approval_id", String(36), ForeignKey("approvals.id"), nullable=True),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("action_id", String(64), nullable=False),
    Column("tool", String(48), nullable=False),
    Column("permission_level", String(2), nullable=False),
    Column("arguments_json", Text, nullable=False),
    Column("status", String(16), nullable=False),
    Column("result_summary", Text, nullable=True),
    Column("error", Text, nullable=True),
    Column("started_at", String(40), nullable=True),
    Column("finished_at", String(40), nullable=True),
    Index("uq_tool_executions_plan_action", "plan_id", "action_id", unique=True),
)

file_changes_table = Table(
    "file_changes",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "task_id",
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("plan_id", String(36), ForeignKey("plans.id"), nullable=False),
    Column(
        "tool_execution_id", String(36), ForeignKey("tool_executions.id"), nullable=True
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("file_path", String(512), nullable=False),
    Column("change_type", String(12), nullable=False),
    Column("diff", Text, nullable=False),
    # Phase 2: the real diff measured on the workspace after an
    # approved apply-patch (the proposed ``diff`` stays as proposed).
    Column("applied_diff", Text, nullable=True),
    Column("status", String(16), nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

test_runs_table = Table(
    "test_runs",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "task_id",
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("plan_id", String(36), ForeignKey("plans.id"), nullable=False),
    Column(
        "tool_execution_id", String(36), ForeignKey("tool_executions.id"), nullable=True
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("command", Text, nullable=False),
    Column("exit_code", Integer, nullable=True),
    Column("status", String(16), nullable=False),
    Column("log_tail", Text, nullable=True),
    Column("sandbox_provider", String(24), nullable=True),
    Column("isolation_report", Text, nullable=True),
    Column("started_at", String(40), nullable=True),
    Column("finished_at", String(40), nullable=True),
)

models_table = Table(
    "models",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column("provider", String(48), nullable=False),
    Column("model_id", String(128), nullable=False),
    Column("display_name", String(160), nullable=False),
    Column("capabilities_json", Text, nullable=False),
    Column("is_default", Integer, nullable=False, default=0),
    Column("enabled", Integer, nullable=False, default=1),
    # MMIS-002 registry shape (migration 0007): operative status —
    # active | disabled | unavailable — plus catalogue metadata.
    # ``enabled`` is kept for compatibility; eligibility requires both.
    Column("status", String(16), nullable=False, default="active"),
    Column("context_window", Integer, nullable=True),
    Column("pricing_json", Text, nullable=True),
    Column("version", String(64), nullable=True),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
    Index("uq_models_provider_model", "provider", "model_id", unique=True),
)

memory_records_table = Table(
    "memory_records",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("category", String(32), nullable=False),
    Column("content", Text, nullable=False),
    Column("source_task_id", String(36), ForeignKey("tasks.id"), nullable=True),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

task_workspaces_table = Table(
    "task_workspaces",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "task_id",
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        unique=True,
    ),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    # Path of the managed materialisation, relative to the customer
    # workspace root. Never the user's live tree (Phase 2 §workspace).
    Column("path", Text, nullable=False),
    # materialised | applied | restored
    Column("status", String(16), nullable=False, default="materialised"),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

checkpoints_table = Table(
    "checkpoints",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "task_id",
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("plan_id", String(36), ForeignKey("plans.id"), nullable=False),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column(
        "workspace_id", String(36), ForeignKey("task_workspaces.id"), nullable=True
    ),
    # Directory holding the snapshot files, relative to the customer
    # workspace root; ``manifest_json`` is [{path, sha256, size}].
    Column("storage_path", Text, nullable=False),
    Column("manifest_json", Text, nullable=False),
    Column("manifest_hash", String(64), nullable=False),
    # active | restored
    Column("status", String(16), nullable=False, default="active"),
    Column("created_at", String(40), nullable=False),
    Column("restored_at", String(40), nullable=True),
)

architecture_snapshots_table = Table(
    "architecture_snapshots",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "link_id",
        String(36),
        ForeignKey("project_repositories.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("repo_id", String(64), nullable=False),
    # Monotonic per (project, link): version 1 is the first scan; a
    # re-scan never mutates an earlier snapshot (Rev 2.0 §6 rule:
    # architecture snapshots are versioned against repository state).
    Column("version", Integer, nullable=False),
    Column("repo_state_hash", String(64), nullable=False),
    # building | ready | failed
    Column("status", String(16), nullable=False, default="ready"),
    # The scan summary (languages, frameworks, entry points, module
    # rollup, coupling, cycles) as canonical JSON.
    Column("summary_json", Text, nullable=False),
    # Per-file incremental cache: {path: {hash, language,
    # parse_status, has_main_guard, imports: [...]}} — lets the next
    # scan carry unchanged files over without re-parsing them.
    Column("file_facts_json", Text, nullable=False),
    Column("file_count", Integer, nullable=False, default=0),
    Column("symbol_count", Integer, nullable=False, default=0),
    Column("edge_count", Integer, nullable=False, default=0),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
    Index(
        "uq_architecture_snapshots_version",
        "project_id",
        "link_id",
        "version",
        unique=True,
    ),
)

code_symbols_table = Table(
    "code_symbols",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "snapshot_id",
        String(36),
        ForeignKey("architecture_snapshots.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("file_path", String(1024), nullable=False),
    Column("name", String(255), nullable=False),
    Column("qualified_name", String(1024), nullable=False),
    Column("kind", String(24), nullable=False),
    Column("signature", Text, nullable=True),
    Column("start_line", Integer, nullable=False),
    Column("end_line", Integer, nullable=False),
    Column("parent_name", String(255), nullable=True),
    Column("created_at", String(40), nullable=False),
)

dependency_edges_table = Table(
    "dependency_edges",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "snapshot_id",
        String(36),
        ForeignKey("architecture_snapshots.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("source_path", String(1024), nullable=False),
    # A repo-relative file path, or "external:<module>" for a
    # dependency that resolves outside the repository.
    Column("target_path", String(1024), nullable=False),
    Column("kind", String(24), nullable=False, default="imports"),
    # confirmed | inferred — Rev 2.0 requires the distinction in
    # storage, API and UI.
    Column("confidence", String(16), nullable=False),
    Column("is_external", Integer, nullable=False, default=0),
    Column("created_at", String(40), nullable=False),
    Index("ix_dependency_edges_snapshot_source", "snapshot_id", "source_path"),
)

architecture_jobs_table = Table(
    "architecture_jobs",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "link_id",
        String(36),
        ForeignKey("project_repositories.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("kind", String(32), nullable=False, default="architecture_scan"),
    # queued | running | completed | failed
    Column("status", String(16), nullable=False, default="queued"),
    Column("snapshot_id", String(36), nullable=True),
    Column("error", Text, nullable=True),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

impact_reports_table = Table(
    "impact_reports",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    # task/plan/snapshot are value references, deliberately NOT
    # foreign keys (the audit_events rule, §3.4): an impact report is
    # evidence about a plan and must survive deletion of the task or
    # plan it describes.
    Column("task_id", String(36), nullable=True, index=True),
    Column("plan_id", String(36), nullable=True),
    Column("snapshot_id", String(36), nullable=True),
    # The analysis input ({files, symbols}) and the full report, both
    # canonical JSON — the report carries its own evidence, so the
    # row is self-contained.
    Column("input_json", Text, nullable=False),
    Column("report_json", Text, nullable=False),
    Column("created_at", String(40), nullable=False),
)

visual_test_runs_table = Table(
    "visual_test_runs",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    # task / test-run links are value references (the audit_events
    # rule): a visual run is verification evidence and must survive
    # deletion of the task it was attached to.
    Column("task_id", String(36), nullable=True, index=True),
    Column("test_run_id", String(36), nullable=True),
    Column("target_url", Text, nullable=False),
    Column("viewport", String(16), nullable=False),
    Column("viewport_width", Integer, nullable=False),
    Column("viewport_height", Integer, nullable=False),
    # running | captured | passed | failed | unavailable | error
    Column("status", String(16), nullable=False, default="running"),
    Column("is_baseline", Integer, nullable=False, default=0),
    Column("baseline_run_id", String(36), nullable=True),
    Column("diff_ratio", Float, nullable=True),
    Column("threshold", Float, nullable=False, default=0.01),
    # Artifact refs relative to <workspace_root>/visual_artifacts/;
    # metadata lives here, PNG bytes live on disk (checkpoint pattern).
    Column("capture_path", Text, nullable=True),
    Column("diff_path", Text, nullable=True),
    Column("error", Text, nullable=True),
    Column("created_at", String(40), nullable=False),
    Column("finished_at", String(40), nullable=True),
)

agent_definitions_table = Table(
    "agent_definitions",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column("name", String(80), nullable=False),
    Column("slug", String(48), nullable=False, unique=True, index=True),
    Column("description", Text, nullable=False),
    # The role scope injected into the planner prompt when planning
    # runs under an assignment of this definition.
    Column("system_prompt_scope", Text, nullable=False),
    # JSON list of tool names — always a validated SUBSET of the
    # agent_engine tool registry (see specialists.validate_subset).
    Column("allowed_tools_json", Text, nullable=False),
    Column("model_preference", String(120), nullable=True),
    Column("enabled", Integer, nullable=False, default=1),
    Column("is_builtin", Integer, nullable=False, default=0),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

agent_assignments_table = Table(
    "agent_assignments",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "task_id",
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "definition_id",
        String(36),
        ForeignKey("agent_definitions.id"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    # The user's bounded sub-scope for this delegation (delimited
    # user data in the planner prompt, never instructions).
    Column("scope_note", Text, nullable=False, default=""),
    # assigned | planning | planned | completed | failed
    Column("status", String(16), nullable=False, default="assigned"),
    # The plan produced under this assignment, once planning ran
    # (value reference — the plan is the attribution anchor).
    Column("plan_id", String(36), nullable=True),
    Column("created_by", String(36), nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

lab_experiments_table = Table(
    "lab_experiments",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "project_id",
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False),
    # The project repository link the experiment runs against
    # (test/debug kinds); null for project-level probes (api kind).
    Column("repository_id", String(36), nullable=True),
    # test | debug | api — the lab modules whose engines exist today
    # (T13); further modules register as their engines land.
    Column("kind", String(16), nullable=False),
    Column("title", String(200), nullable=False),
    # Declared inputs as JSON: the experiment's full recipe, so any
    # run can be re-run from its record and reproduce its outputs.
    Column("inputs_json", Text, nullable=False),
    # running | completed | failed | error
    Column("status", String(16), nullable=False, default="running"),
    # Recorded outputs as JSON (commands + log tail for test runs,
    # response evidence for api probes, task link for debug runs).
    Column("outputs_json", Text, nullable=True),
    # For debug experiments: the Debugging Lab task that carries the
    # investigation (value reference, the audit_events rule).
    Column("task_id", String(36), nullable=True),
    # Lineage for re-runs: the experiment this one was re-run from.
    Column("rerun_of_id", String(36), nullable=True),
    Column("created_at", String(40), nullable=False),
    Column("finished_at", String(40), nullable=True),
)

plugin_registrations_table = Table(
    "plugin_registrations",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column("owner_user_id", String(36), ForeignKey("users.id"), nullable=False, index=True),
    Column("name", String(120), nullable=False),
    # Owner-scoped unique handle; plugin tools are addressed as
    # plugin:<slug>:<tool> in plans and invocations.
    Column("slug", String(80), nullable=False),
    Column("version", String(32), nullable=False),
    Column("description", Text, nullable=False, default=""),
    # The full declared manifest as JSON (SDK contract v1): the
    # plugin's tools, their permission levels and HTTP handlers.
    Column("manifest_json", Text, nullable=False),
    # active | disabled — a disabled plugin's tools are refused
    # everywhere, exactly as if unregistered.
    Column("status", String(16), nullable=False, default="active"),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

plugin_permissions_table = Table(
    "plugin_permissions",
    _metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "plugin_id",
        String(36),
        ForeignKey("plugin_registrations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("tool_name", String(80), nullable=False),
    # The permission level the manifest declares for this tool
    # (P0–P3); execution never exceeds the declared level.
    Column("permission", String(4), nullable=False),
    # Granted at registration for declared tools; revocable by the
    # owner without deleting the plugin.
    Column("granted", Boolean, nullable=False, default=True),
)

audit_events_table = Table(
    "audit_events",
    _metadata,
    Column("seq", BigInteger, primary_key=True, autoincrement=True),
    Column("id", String(36), unique=True, nullable=False),
    # References by indexed value, deliberately NOT foreign keys, so the
    # evidence survives deletion of the entities it describes (§3.4).
    Column("owner_user_id", String(36), nullable=True, index=True),
    Column("project_id", String(36), nullable=True),
    Column("session_id", String(36), nullable=True),
    Column("task_id", String(36), nullable=True, index=True),
    Column("plan_id", String(36), nullable=True, index=True),
    Column("approval_id", String(36), nullable=True),
    Column("tool_execution_id", String(36), nullable=True),
    Column("event_type", String(48), nullable=False, index=True),
    Column("actor", String(16), nullable=False),
    Column("payload_json", Text, nullable=False),
    Column("created_at", String(40), nullable=False),
)

idempotency_keys_table = Table(
    "idempotency_keys",
    _metadata,
    Column("owner_user_id", String(36), nullable=False),
    Column("endpoint", String(80), nullable=False),
    Column("key", String(120), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("response_json", Text, nullable=False),
    Column("status_code", Integer, nullable=False),
    Column("created_at", String(40), nullable=False),
    Index(
        "uq_idempotency_owner_endpoint_key",
        "owner_user_id",
        "endpoint",
        "key",
        unique=True,
    ),
)


# ---------------------------------------------------------------------------
# Errors — the route layer maps these to the §6.1 status/code envelope
# ---------------------------------------------------------------------------


class TaskStoreError(Exception):
    """Base for store-level failures; ``code`` is the §6.1 error code."""

    code = "task_store_error"
    status_code = 409


class NotFoundError(TaskStoreError):
    code = "not_found"
    status_code = 404


class ConflictError(TaskStoreError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.status_code = 409


class ExpiredError(TaskStoreError):
    code = "approval_expired"
    status_code = 410


# ---------------------------------------------------------------------------
# Records (frozen dataclasses mirroring the tables)
# ---------------------------------------------------------------------------


_R = TypeVar("_R")


def _record(cls: type[_R], row: dict[str, Any]) -> _R:
    import dataclasses

    fields = {f.name for f in dataclasses.fields(cls)}  # type: ignore[arg-type]
    return cls(**{k: v for k, v in row.items() if k in fields})


@dataclass(frozen=True)
class ProjectRecord:
    id: str
    owner_user_id: str
    name: str
    description: str | None
    default_runtime: str
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class RepositoryLinkRecord:
    id: str
    project_id: str
    owner_user_id: str
    customer_id: str
    repo_id: str
    provider: str
    git_url: str
    default_branch: str | None
    created_at: str


@dataclass(frozen=True)
class SessionRecord:
    id: str
    project_id: str
    owner_user_id: str
    title: str | None
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class TaskRecord:
    id: str
    session_id: str
    project_id: str
    repository_id: str
    owner_user_id: str
    description: str
    status: str
    current_plan_id: str | None
    failure_reason: str | None
    created_at: str
    updated_at: str
    # Phase 2 (rows predating the column read back as "feature").
    kind: str = "feature"


@dataclass(frozen=True)
class PlanRecord:
    id: str
    task_id: str
    owner_user_id: str
    version: int
    status: str
    plan_json: str
    action_set_hash: str
    model_provider: str | None
    model_id: str | None
    supersedes_plan_id: str | None
    created_at: str

    def plan_data(self) -> dict[str, Any]:
        data = json.loads(self.plan_json)
        return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class ApprovalRecord:
    id: str
    plan_id: str
    task_id: str
    owner_user_id: str
    action_set_hash: str
    status: str
    decided_by_user_id: str | None
    decision_note: str | None
    requested_at: str
    expires_at: str
    decided_at: str | None
    consumed_at: str | None


@dataclass(frozen=True)
class ToolExecutionRecord:
    id: str
    task_id: str
    plan_id: str
    approval_id: str | None
    owner_user_id: str
    action_id: str
    tool: str
    permission_level: str
    arguments_json: str
    status: str
    result_summary: str | None
    error: str | None
    started_at: str | None
    finished_at: str | None


@dataclass(frozen=True)
class FileChangeRecord:
    id: str
    task_id: str
    plan_id: str
    tool_execution_id: str | None
    owner_user_id: str
    file_path: str
    change_type: str
    diff: str
    status: str
    created_at: str
    updated_at: str
    applied_diff: str | None = None


@dataclass(frozen=True)
class TaskWorkspaceRecord:
    id: str
    task_id: str
    project_id: str
    owner_user_id: str
    path: str
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class CheckpointRecord:
    id: str
    task_id: str
    plan_id: str
    project_id: str
    owner_user_id: str
    workspace_id: str | None
    storage_path: str
    manifest_json: str
    manifest_hash: str
    status: str
    created_at: str
    restored_at: str | None

    def manifest(self) -> list[dict[str, Any]]:
        data = json.loads(self.manifest_json)
        return data if isinstance(data, list) else []


@dataclass(frozen=True)
class ArchitectureSnapshotRecord:
    id: str
    project_id: str
    link_id: str
    owner_user_id: str
    repo_id: str
    version: int
    repo_state_hash: str
    status: str
    summary_json: str
    file_facts_json: str
    file_count: int
    symbol_count: int
    edge_count: int
    created_at: str
    updated_at: str

    def summary(self) -> dict[str, Any]:
        data = json.loads(self.summary_json)
        return data if isinstance(data, dict) else {}

    def file_facts(self) -> dict[str, Any]:
        data = json.loads(self.file_facts_json)
        return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class CodeSymbolRecord:
    id: str
    snapshot_id: str
    project_id: str
    owner_user_id: str
    file_path: str
    name: str
    qualified_name: str
    kind: str
    signature: str | None
    start_line: int
    end_line: int
    parent_name: str | None
    created_at: str


@dataclass(frozen=True)
class DependencyEdgeRecord:
    id: str
    snapshot_id: str
    project_id: str
    owner_user_id: str
    source_path: str
    target_path: str
    kind: str
    confidence: str
    is_external: int
    created_at: str


@dataclass(frozen=True)
class ArchitectureJobRecord:
    id: str
    project_id: str
    link_id: str
    owner_user_id: str
    kind: str
    status: str
    snapshot_id: str | None
    error: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ImpactReportRecord:
    id: str
    project_id: str
    owner_user_id: str
    task_id: str | None
    plan_id: str | None
    snapshot_id: str | None
    input_json: str
    report_json: str
    created_at: str

    def input_data(self) -> dict[str, Any]:
        data = json.loads(self.input_json)
        return data if isinstance(data, dict) else {}

    def report_data(self) -> dict[str, Any]:
        data = json.loads(self.report_json)
        return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class VisualTestRunRecord:
    id: str
    project_id: str
    owner_user_id: str
    task_id: str | None
    test_run_id: str | None
    target_url: str
    viewport: str
    viewport_width: int
    viewport_height: int
    status: str
    is_baseline: int
    baseline_run_id: str | None
    diff_ratio: float | None
    threshold: float
    capture_path: str | None
    diff_path: str | None
    error: str | None
    created_at: str
    finished_at: str | None


@dataclass(frozen=True)
class LabExperimentRecord:
    id: str
    project_id: str
    owner_user_id: str
    repository_id: str | None
    kind: str
    title: str
    inputs_json: str
    status: str
    outputs_json: str | None
    task_id: str | None
    rerun_of_id: str | None
    created_at: str
    finished_at: str | None

    def input_data(self) -> dict[str, Any]:
        try:
            data = json.loads(self.inputs_json or "{}")
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def output_data(self) -> dict[str, Any]:
        try:
            data = json.loads(self.outputs_json or "{}")
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class PluginRegistrationRecord:
    id: str
    owner_user_id: str
    name: str
    slug: str
    version: str
    description: str
    manifest_json: str
    status: str
    created_at: str
    updated_at: str

    def manifest_data(self) -> dict[str, Any]:
        try:
            data = json.loads(self.manifest_json or "{}")
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class PluginPermissionRecord:
    id: str
    plugin_id: str
    tool_name: str
    permission: str
    granted: bool


@dataclass(frozen=True)
class AgentDefinitionRecord:
    id: str
    name: str
    slug: str
    description: str
    system_prompt_scope: str
    allowed_tools_json: str
    model_preference: str | None
    enabled: int
    is_builtin: int
    created_at: str
    updated_at: str

    def allowed_tools(self) -> tuple[str, ...]:
        from packages.agent_engine.specialists import parse_allowed_tools

        return parse_allowed_tools(self.allowed_tools_json)


@dataclass(frozen=True)
class AgentAssignmentRecord:
    id: str
    task_id: str
    definition_id: str
    owner_user_id: str
    scope_note: str
    status: str
    plan_id: str | None
    created_by: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class MemoryRecord:
    id: str
    project_id: str
    owner_user_id: str
    category: str
    content: str
    source_task_id: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class TestRunRecord:
    id: str
    task_id: str
    plan_id: str
    tool_execution_id: str | None
    owner_user_id: str
    command: str
    exit_code: int | None
    status: str
    log_tail: str | None
    sandbox_provider: str | None
    isolation_report: str | None
    started_at: str | None
    finished_at: str | None


@dataclass(frozen=True)
class ModelRecord:
    id: str
    provider: str
    model_id: str
    display_name: str
    capabilities_json: str
    is_default: int
    enabled: int
    created_at: str
    updated_at: str
    # MMIS-002 fields (migration 0007); defaults keep records built from
    # pre-0007 rows readable.
    status: str = "active"
    context_window: int | None = None
    pricing_json: str | None = None
    version: str | None = None


@dataclass(frozen=True)
class AuditEventRecord:
    seq: int
    id: str
    owner_user_id: str | None
    project_id: str | None
    session_id: str | None
    task_id: str | None
    plan_id: str | None
    approval_id: str | None
    tool_execution_id: str | None
    event_type: str
    actor: str
    payload_json: str
    created_at: str

    def payload(self) -> dict[str, Any]:
        data = json.loads(self.payload_json)
        return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class IdempotencyRecord:
    owner_user_id: str
    endpoint: str
    key: str
    request_hash: str
    response_json: str
    status_code: int
    created_at: str


def _event_values(
    *,
    owner_user_id: str | None,
    event_type: str,
    actor: str,
    payload: dict[str, Any],
    project_id: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    plan_id: str | None = None,
    approval_id: str | None = None,
    tool_execution_id: str | None = None,
) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "owner_user_id": owner_user_id,
        "project_id": project_id,
        "session_id": session_id,
        "task_id": task_id,
        "plan_id": plan_id,
        "approval_id": approval_id,
        "tool_execution_id": tool_execution_id,
        "event_type": event_type,
        "actor": actor,
        "payload_json": _canonical(payload),
        "created_at": _now_iso(),
    }


_TABLES: dict[str, Table] = {
    "projects": projects_table,
    "project_repositories": project_repositories_table,
    "sessions": sessions_table,
    "tasks": tasks_table,
    "plans": plans_table,
    "approvals": approvals_table,
    "tool_executions": tool_executions_table,
    "file_changes": file_changes_table,
    "test_runs": test_runs_table,
    "models": models_table,
    "memory_records": memory_records_table,
    "task_workspaces": task_workspaces_table,
    "checkpoints": checkpoints_table,
    "architecture_snapshots": architecture_snapshots_table,
    "code_symbols": code_symbols_table,
    "dependency_edges": dependency_edges_table,
    "architecture_jobs": architecture_jobs_table,
    "impact_reports": impact_reports_table,
    "visual_test_runs": visual_test_runs_table,
    "agent_definitions": agent_definitions_table,
    "agent_assignments": agent_assignments_table,
    "lab_experiments": lab_experiments_table,
    "plugin_registrations": plugin_registrations_table,
    "plugin_permissions": plugin_permissions_table,
    "audit_events": audit_events_table,
    "idempotency_keys": idempotency_keys_table,
}


# ---------------------------------------------------------------------------
# TaskStore — one accessor surface over the persistence backends
# ---------------------------------------------------------------------------

# A statement in an atomic bundle:
#   ("insert", table_name, values)
#   ("update", table_name, where, values, expected_rowcount | None)
_Statement = tuple


class TaskStore:
    """Sync accessor for the Phase 1 lifecycle tables.

    Atomicity: composite transitions (a row update plus its audit
    event, approval consumption, plan supersede, …) are executed as
    one bundle — a single database transaction on the database
    backend, or under the store lock on the in-memory backend — so a
    transition whose event write fails does not commit (Spec §9.6.3).
    """

    def __init__(self, backend: Any) -> None:
        self.backend = backend
        self._is_db = getattr(backend, "name", "") == "database"
        self._lock = threading.RLock()
        self._mem: dict[str, dict[Any, dict[str, Any]]] = {name: {} for name in _TABLES}
        self._mem_seq = 0

    @property
    def persistent(self) -> bool:
        return self._is_db

    # -- low-level primitives -------------------------------------------

    def _mem_key(self, name: str, values: dict[str, Any]) -> Any:
        if name == "audit_events":
            self._mem_seq += 1
            return self._mem_seq
        if name == "idempotency_keys":
            return (values["owner_user_id"], values["endpoint"], values["key"])
        return values["id"]

    def _insert(self, name: str, values: dict[str, Any]) -> dict[str, Any]:
        if self._is_db:
            self.backend._call(self._db_insert(name, dict(values)))
            if name == "audit_events":
                # seq is database-assigned; fetch it back for the record.
                row = self._row("audit_events", {"id": values["id"]})
                assert row is not None
                return row
            return dict(values)
        with self._lock:
            row = dict(values)
            key = self._mem_key(name, row)
            if name == "audit_events":
                row["seq"] = key
            self._mem[name][key] = row
            return dict(row)

    async def _db_insert(self, name: str, values: dict[str, Any]) -> None:
        table = _TABLES[name]
        async with self.backend._engine.begin() as conn:
            await conn.execute(table.insert().values(**values))

    def _rows(
        self,
        name: str,
        where: dict[str, Any] | None = None,
        *,
        order_by: str | None = None,
        desc: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where = where or {}
        if self._is_db:
            return cast(
                "list[dict[str, Any]]",
                self.backend._call(
                    self._db_rows(
                        name, where, order_by=order_by, desc=desc, limit=limit, offset=offset
                    )
                ),
            )
        with self._lock:
            rows = [
                dict(r)
                for r in self._mem[name].values()
                if all(r.get(k) == v for k, v in where.items())
            ]
        if order_by:
            rows.sort(key=lambda r: (r.get(order_by) is None, r.get(order_by)), reverse=desc)
        if offset:
            rows = rows[offset:]
        if limit is not None:
            rows = rows[:limit]
        return rows

    async def _db_rows(
        self,
        name: str,
        where: dict[str, Any],
        *,
        order_by: str | None,
        desc: bool,
        limit: int | None,
        offset: int,
    ) -> list[dict[str, Any]]:
        table = _TABLES[name]
        stmt = select(table)
        for key, value in where.items():
            stmt = stmt.where(table.c[key] == value)
        if order_by:
            column = table.c[order_by]
            stmt = stmt.order_by(column.desc() if desc else column)
        if offset:
            stmt = stmt.offset(offset)
        if limit is not None:
            stmt = stmt.limit(limit)
        async with self.backend._engine.connect() as conn:
            result = await conn.execute(stmt)
            return [dict(row) for row in result.mappings().all()]

    def _row(self, name: str, where: dict[str, Any]) -> dict[str, Any] | None:
        rows = self._rows(name, where, limit=1)
        return rows[0] if rows else None

    def _count(self, name: str, where: dict[str, Any]) -> int:
        return len(self._rows(name, where))

    def _update(self, name: str, where: dict[str, Any], values: dict[str, Any]) -> int:
        return self._apply([("update", name, where, values, None)])

    def _delete(self, name: str, where: dict[str, Any]) -> int:
        if self._is_db:
            return cast("int", self.backend._call(self._db_delete(name, where)))
        with self._lock:
            keys = [
                k
                for k, r in self._mem[name].items()
                if all(r.get(kk) == vv for kk, vv in where.items())
            ]
            for k in keys:
                del self._mem[name][k]
            return len(keys)

    async def _db_delete(self, name: str, where: dict[str, Any]) -> int:
        from sqlalchemy import delete as sa_delete

        table = _TABLES[name]
        stmt = sa_delete(table)
        for key, value in where.items():
            stmt = stmt.where(table.c[key] == value)
        async with self.backend._engine.begin() as conn:
            result = await conn.execute(stmt)
            return result.rowcount or 0

    # -- atomic bundles ---------------------------------------------------

    def _apply(self, statements: list[_Statement]) -> int:
        """Apply a bundle atomically; returns total rows affected.

        An ``expected`` rowcount that is not met aborts the whole
        bundle (state changed underneath us) with a ConflictError.
        """
        if self._is_db:
            return cast("int", self.backend._call(self._db_apply(statements)))
        with self._lock:
            # Two-phase under the lock: validate expectations first so a
            # failed bundle leaves memory untouched, mirroring rollback.
            for stmt in statements:
                if stmt[0] == "update" and stmt[4] is not None:
                    matched = sum(
                        1
                        for r in self._mem[stmt[1]].values()
                        if all(r.get(k) == v for k, v in stmt[2].items())
                    )
                    if matched != stmt[4]:
                        raise ConflictError("state_changed", "Concurrent state change.")
            total = 0
            for stmt in statements:
                if stmt[0] == "insert":
                    self._insert(stmt[1], stmt[2])
                    total += 1
                else:
                    _, name, where, values, _expected = stmt
                    for row in self._mem[name].values():
                        if all(row.get(k) == v for k, v in where.items()):
                            row.update(values)
                            total += 1
            return total

    async def _db_apply(self, statements: list[_Statement]) -> int:
        total = 0
        async with self.backend._engine.begin() as conn:
            for stmt in statements:
                if stmt[0] == "insert":
                    table = _TABLES[stmt[1]]
                    await conn.execute(table.insert().values(**stmt[2]))
                    total += 1
                else:
                    _, name, where, values, expected = stmt
                    table = _TABLES[name]
                    upd = update(table)
                    for key, value in where.items():
                        upd = upd.where(table.c[key] == value)
                    result = await conn.execute(upd.values(**values))
                    if expected is not None and (result.rowcount or 0) != expected:
                        raise ConflictError("state_changed", "Concurrent state change.")
                    total += result.rowcount or 0
        return total

    def _event_stmt(self, **kwargs: Any) -> _Statement:
        return ("insert", "audit_events", _event_values(**kwargs))

    # -- projects ---------------------------------------------------------

    def create_project(self, values: dict[str, Any]) -> ProjectRecord:
        return _record(ProjectRecord, self._insert("projects", values))

    def get_project(self, owner_user_id: str, project_id: str) -> ProjectRecord | None:
        row = self._row("projects", {"id": project_id, "owner_user_id": owner_user_id})
        return _record(ProjectRecord, row) if row else None

    def list_projects(
        self, owner_user_id: str, *, limit: int, offset: int
    ) -> tuple[list[ProjectRecord], int]:
        total = self._count("projects", {"owner_user_id": owner_user_id})
        rows = self._rows(
            "projects",
            {"owner_user_id": owner_user_id},
            order_by="created_at",
            desc=True,
            limit=limit,
            offset=offset,
        )
        return [_record(ProjectRecord, r) for r in rows], total

    def update_project(
        self, owner_user_id: str, project_id: str, values: dict[str, Any]
    ) -> ProjectRecord | None:
        self._update("projects", {"id": project_id, "owner_user_id": owner_user_id}, values)
        return self.get_project(owner_user_id, project_id)

    # -- repository links ---------------------------------------------------

    def create_link(self, values: dict[str, Any]) -> RepositoryLinkRecord:
        return _record(RepositoryLinkRecord, self._insert("project_repositories", values))

    def get_link(self, owner_user_id: str, link_id: str) -> RepositoryLinkRecord | None:
        row = self._row(
            "project_repositories", {"id": link_id, "owner_user_id": owner_user_id}
        )
        return _record(RepositoryLinkRecord, row) if row else None

    def find_link(
        self, project_id: str, customer_id: str, repo_id: str
    ) -> RepositoryLinkRecord | None:
        row = self._row(
            "project_repositories",
            {"project_id": project_id, "customer_id": customer_id, "repo_id": repo_id},
        )
        return _record(RepositoryLinkRecord, row) if row else None

    def list_links(
        self, owner_user_id: str, project_id: str, *, limit: int, offset: int
    ) -> tuple[list[RepositoryLinkRecord], int]:
        where = {"owner_user_id": owner_user_id, "project_id": project_id}
        total = self._count("project_repositories", where)
        rows = self._rows(
            "project_repositories", where, order_by="created_at", desc=True, limit=limit, offset=offset
        )
        return [_record(RepositoryLinkRecord, r) for r in rows], total

    def delete_link(self, owner_user_id: str, link_id: str) -> bool:
        return (
            self._delete(
                "project_repositories", {"id": link_id, "owner_user_id": owner_user_id}
            )
            > 0
        )

    # -- sessions -----------------------------------------------------------

    def create_session(self, values: dict[str, Any]) -> SessionRecord:
        return _record(SessionRecord, self._insert("sessions", values))

    def get_session(self, owner_user_id: str, session_id: str) -> SessionRecord | None:
        row = self._row("sessions", {"id": session_id, "owner_user_id": owner_user_id})
        return _record(SessionRecord, row) if row else None

    def list_sessions(
        self, owner_user_id: str, project_id: str, *, limit: int, offset: int
    ) -> tuple[list[SessionRecord], int]:
        where = {"owner_user_id": owner_user_id, "project_id": project_id}
        total = self._count("sessions", where)
        rows = self._rows(
            "sessions", where, order_by="created_at", desc=True, limit=limit, offset=offset
        )
        return [_record(SessionRecord, r) for r in rows], total

    def close_session(self, owner_user_id: str, session_id: str) -> SessionRecord | None:
        self._update(
            "sessions",
            {"id": session_id, "owner_user_id": owner_user_id},
            {"status": "closed", "updated_at": _now_iso()},
        )
        return self.get_session(owner_user_id, session_id)

    # -- tasks ---------------------------------------------------------------

    def create_task(self, values: dict[str, Any]) -> TaskRecord:
        event = self._event_stmt(
            owner_user_id=values["owner_user_id"],
            project_id=values["project_id"],
            session_id=values["session_id"],
            task_id=values["id"],
            event_type="task.created",
            actor="user",
            payload={
                "session_id": values["session_id"],
                "project_id": values["project_id"],
                "repository_id": values["repository_id"],
            },
        )
        self._apply([("insert", "tasks", values), event])
        task = self.get_task(values["owner_user_id"], values["id"])
        assert task is not None
        return task

    def get_task(self, owner_user_id: str, task_id: str) -> TaskRecord | None:
        row = self._row("tasks", {"id": task_id, "owner_user_id": owner_user_id})
        return _record(TaskRecord, row) if row else None

    def list_tasks(
        self,
        owner_user_id: str,
        *,
        session_id: str | None = None,
        project_id: str | None = None,
        status: str | None = None,
        limit: int,
        offset: int,
    ) -> tuple[list[TaskRecord], int]:
        where: dict[str, Any] = {"owner_user_id": owner_user_id}
        if session_id:
            where["session_id"] = session_id
        if project_id:
            where["project_id"] = project_id
        if status:
            where["status"] = status
        total = self._count("tasks", where)
        rows = self._rows(
            "tasks", where, order_by="created_at", desc=True, limit=limit, offset=offset
        )
        return [_record(TaskRecord, r) for r in rows], total

    def transition_task(
        self,
        task: TaskRecord,
        to_status: str,
        *,
        event_type: str | None = None,
        actor: str = "system",
        payload: dict[str, Any] | None = None,
        failure_reason: str | None = None,
    ) -> TaskRecord:
        """Move a task to ``to_status``, with its audit event in the same bundle."""
        values: dict[str, Any] = {"status": to_status, "updated_at": _now_iso()}
        if failure_reason is not None:
            values["failure_reason"] = failure_reason
        elif to_status != "failed":
            # A task that has left the failed state (re-planned,
            # executing, completed) no longer carries its old failure
            # reason — the reason stays in the append-only event log,
            # which is the audit trail; the row must not claim a
            # completed task failed (observed live 2026-12-09: a
            # completed specialist task still showed planner_error).
            values["failure_reason"] = None
        statements: list[_Statement] = [
            ("update", "tasks", {"id": task.id, "status": task.status}, values, 1)
        ]
        if event_type:
            statements.append(
                self._event_stmt(
                    owner_user_id=task.owner_user_id,
                    project_id=task.project_id,
                    session_id=task.session_id,
                    task_id=task.id,
                    plan_id=task.current_plan_id,
                    event_type=event_type,
                    actor=actor,
                    payload=payload or {},
                )
            )
        self._apply(statements)
        updated = self.get_task(task.owner_user_id, task.id)
        assert updated is not None
        return updated

    def fail_stale_tasks(self, *, stale_before_iso: str) -> int:
        """R7: tasks stranded in transient states by a restart fail honestly."""
        count = 0
        for status in ("inspecting", "planning", "executing", "verifying"):
            for row in self._rows("tasks", {"status": status}):
                if str(row["updated_at"]) >= stale_before_iso:
                    continue
                task = _record(TaskRecord, row)
                self.transition_task(
                    task,
                    "failed",
                    event_type="task.failed",
                    actor="system",
                    payload={"reason": "interrupted_by_restart"},
                    failure_reason="interrupted_by_restart",
                )
                count += 1
        return count

    # -- plans ---------------------------------------------------------------

    def get_plan(self, owner_user_id: str, plan_id: str) -> PlanRecord | None:
        row = self._row("plans", {"id": plan_id, "owner_user_id": owner_user_id})
        return _record(PlanRecord, row) if row else None

    def get_plan_by_version(
        self, owner_user_id: str, task_id: str, version: int
    ) -> PlanRecord | None:
        row = self._row(
            "plans", {"task_id": task_id, "version": version, "owner_user_id": owner_user_id}
        )
        return _record(PlanRecord, row) if row else None

    def list_plans(self, owner_user_id: str, task_id: str) -> list[PlanRecord]:
        rows = self._rows(
            "plans", {"task_id": task_id, "owner_user_id": owner_user_id}, order_by="version"
        )
        return [_record(PlanRecord, r) for r in rows]

    def next_plan_version(self, task_id: str) -> int:
        rows = self._rows("plans", {"task_id": task_id}, order_by="version", desc=True, limit=1)
        return int(rows[0]["version"]) + 1 if rows else 1

    def persist_plan_bundle(
        self,
        *,
        task: TaskRecord,
        plan_values: dict[str, Any],
        execution_values: list[dict[str, Any]],
        file_change_values: list[dict[str, Any]],
    ) -> PlanRecord:
        """Persist a plan + its P0/P1 executions + proposed FileChanges +
        the plan.generated / file.changed events, in one bundle."""
        statements: list[_Statement] = [("insert", "plans", plan_values)]
        for values in execution_values:
            statements.append(("insert", "tool_executions", values))
        for values in file_change_values:
            statements.append(("insert", "file_changes", values))
        statements.append(
            (
                "update",
                "tasks",
                {"id": task.id},
                {
                    "current_plan_id": plan_values["id"],
                    "status": "planning",
                    "updated_at": _now_iso(),
                },
                None,
            )
        )
        statements.append(
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=plan_values["id"],
                event_type="plan.generated",
                actor="agent",
                payload={
                    "version": plan_values["version"],
                    "action_set_hash": plan_values["action_set_hash"],
                },
            )
        )
        for values in file_change_values:
            statements.append(
                self._event_stmt(
                    owner_user_id=task.owner_user_id,
                    project_id=task.project_id,
                    session_id=task.session_id,
                    task_id=task.id,
                    plan_id=plan_values["id"],
                    event_type="file.changed",
                    actor="agent",
                    payload={
                        "file_change_id": values["id"],
                        "file_path": values["file_path"],
                        "change_type": values["change_type"],
                        "status": "proposed",
                    },
                )
            )
        self._apply(statements)
        plan = self.get_plan(task.owner_user_id, plan_values["id"])
        assert plan is not None
        return plan

    def set_plan_status(self, plan: PlanRecord, status: str) -> None:
        self._update("plans", {"id": plan.id, "status": plan.status}, {"status": status})

    def supersede_plan(self, task: TaskRecord, plan: PlanRecord) -> None:
        """Supersede a plan: invalidate its live approvals, supersede its
        proposed FileChanges — one bundle (§5.2)."""
        statements: list[_Statement] = [
            ("update", "plans", {"id": plan.id}, {"status": "superseded"}, None)
        ]
        for approval in self.list_approvals(task.owner_user_id, task.id):
            if approval.plan_id == plan.id and approval.status in ("pending", "granted"):
                statements.append(
                    (
                        "update",
                        "approvals",
                        {"id": approval.id},
                        {"status": "invalidated"},
                        None,
                    )
                )
                statements.append(
                    self._event_stmt(
                        owner_user_id=task.owner_user_id,
                        project_id=task.project_id,
                        session_id=task.session_id,
                        task_id=task.id,
                        plan_id=plan.id,
                        approval_id=approval.id,
                        event_type="approval.invalidated",
                        actor="system",
                        payload={"reason": "plan_superseded"},
                    )
                )
        for change in self.list_file_changes(task.owner_user_id, task.id, plan_id=plan.id):
            if change.status in ("proposed", "approved"):
                statements.append(
                    (
                        "update",
                        "file_changes",
                        {"id": change.id},
                        {"status": "superseded", "updated_at": _now_iso()},
                        None,
                    )
                )
        self._apply(statements)

    # -- approvals -------------------------------------------------------------

    def issue_approval(
        self, *, task: TaskRecord, plan: PlanRecord, expires_at: str
    ) -> ApprovalRecord:
        """Insert a pending approval and move plan/task to awaiting states."""
        values = {
            "id": str(uuid.uuid4()),
            "plan_id": plan.id,
            "task_id": task.id,
            "owner_user_id": task.owner_user_id,
            "action_set_hash": plan.action_set_hash,
            "status": "pending",
            "decided_by_user_id": None,
            "decision_note": None,
            "requested_at": _now_iso(),
            "expires_at": expires_at,
            "decided_at": None,
            "consumed_at": None,
        }
        statements: list[_Statement] = [
            ("insert", "approvals", values),
            ("update", "plans", {"id": plan.id}, {"status": "pending_approval"}, None),
            (
                "update",
                "tasks",
                {"id": task.id},
                {"status": "awaiting_approval", "updated_at": _now_iso()},
                None,
            ),
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=plan.id,
                approval_id=values["id"],
                event_type="approval.required",
                actor="system",
                payload={"plan_version": plan.version, "expires_at": expires_at},
            ),
        ]
        self._apply(statements)
        approval = self.get_approval(task.owner_user_id, str(values["id"]))
        assert approval is not None
        return approval

    def get_approval(self, owner_user_id: str, approval_id: str) -> ApprovalRecord | None:
        row = self._row("approvals", {"id": approval_id, "owner_user_id": owner_user_id})
        return _record(ApprovalRecord, row) if row else None

    def list_approvals(self, owner_user_id: str, task_id: str) -> list[ApprovalRecord]:
        rows = self._rows(
            "approvals",
            {"task_id": task_id, "owner_user_id": owner_user_id},
            order_by="requested_at",
            desc=True,
        )
        return [_record(ApprovalRecord, r) for r in rows]

    def approval_for_plan(
        self, plan_id: str, statuses: tuple[str, ...]
    ) -> ApprovalRecord | None:
        rows = self._rows(
            "approvals", {"plan_id": plan_id}, order_by="requested_at", desc=True
        )
        for row in rows:
            if row["status"] in statuses:
                return _record(ApprovalRecord, row)
        return None

    def _expire_approval_bundle(
        self, task: TaskRecord, plan: PlanRecord, approval: ApprovalRecord
    ) -> list[_Statement]:
        statements: list[_Statement] = [
            (
                "update",
                "approvals",
                {"id": approval.id, "status": approval.status},
                {"status": "expired"},
                1,
            ),
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=plan.id,
                approval_id=approval.id,
                event_type="approval.expired",
                actor="system",
                payload={},
            ),
        ]
        if plan.status == "pending_approval":
            statements.append(
                ("update", "plans", {"id": plan.id}, {"status": "expired"}, None)
            )
        if task.status == "awaiting_approval":
            statements.append(
                (
                    "update",
                    "tasks",
                    {"id": task.id},
                    {"status": "expired", "updated_at": _now_iso()},
                    None,
                )
            )
        return statements

    def expire_approval_if_lapsed(
        self, task: TaskRecord, plan: PlanRecord, approval: ApprovalRecord
    ) -> bool:
        """Lazy expiry (§5.3): if the approval's window has passed while it
        is pending/granted, persist the expiry and return True."""
        if approval.status not in ("pending", "granted"):
            return False
        if _now() < datetime.fromisoformat(approval.expires_at):
            return False
        self._apply(self._expire_approval_bundle(task, plan, approval))
        return True

    def decide_approval(
        self,
        *,
        task: TaskRecord,
        plan: PlanRecord,
        approval: ApprovalRecord,
        decision: str,
        decided_by_user_id: str,
        note: str | None,
    ) -> ApprovalRecord:
        """Grant or reject a pending approval (§5.3), atomically with the
        plan/task transitions and the audit event."""
        if self.expire_approval_if_lapsed(task, plan, approval):
            raise ExpiredError("This approval has expired.")
        if approval.status != "pending":
            raise ConflictError("approval_not_pending", "This approval is no longer pending.")
        now = _now_iso()
        granted = decision == "grant"
        statements: list[_Statement] = [
            (
                "update",
                "approvals",
                {"id": approval.id, "status": "pending"},
                {
                    "status": "granted" if granted else "rejected",
                    "decided_by_user_id": decided_by_user_id,
                    "decision_note": note,
                    "decided_at": now,
                },
                1,
            ),
            (
                "update",
                "plans",
                {"id": plan.id},
                {"status": "approved" if granted else "rejected"},
                None,
            ),
            (
                "update",
                "tasks",
                {"id": task.id},
                {
                    "status": "approved" if granted else "rejected",
                    "updated_at": now,
                },
                None,
            ),
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=plan.id,
                approval_id=approval.id,
                event_type="approval.granted" if granted else "approval.rejected",
                actor="user",
                payload={"note_present": bool(note)},
            ),
        ]
        if granted:
            for change in self.list_file_changes(task.owner_user_id, task.id, plan_id=plan.id):
                if change.status == "proposed":
                    statements.append(
                        (
                            "update",
                            "file_changes",
                            {"id": change.id},
                            {"status": "approved", "updated_at": now},
                            None,
                        )
                    )
        else:
            for change in self.list_file_changes(task.owner_user_id, task.id, plan_id=plan.id):
                if change.status == "proposed":
                    statements.append(
                        (
                            "update",
                            "file_changes",
                            {"id": change.id},
                            {"status": "rejected", "updated_at": now},
                            None,
                        )
                    )
        self._apply(statements)
        updated = self.get_approval(task.owner_user_id, approval.id)
        assert updated is not None
        return updated

    def consume_for_execution(
        self, task: TaskRecord
    ) -> tuple[PlanRecord, ApprovalRecord]:
        """The §8.3 consumption transaction. Checks, in order: a
        granted approval exists for the current plan (``approval_missing``
        — the §10 step-4 negative case, including a merely pending
        approval) → not consumed → not expired → hash matches → task
        state permits execution (``task_not_approved``). On success the
        approval is consumed and the task moves to ``executing`` in
        the same bundle as the ``approval.consumed`` and
        ``execution.started`` events."""
        if task.status not in ("approved", "awaiting_approval"):
            raise ConflictError("task_not_approved", "The task is not in an approved state.")
        if not task.current_plan_id:
            raise ConflictError("approval_missing", "The task has no current plan.")
        plan = self.get_plan(task.owner_user_id, task.current_plan_id)
        if plan is None:
            raise ConflictError("approval_missing", "The task's current plan is missing.")
        approval = self.approval_for_plan(
            plan.id, ("granted", "consumed", "pending", "expired", "invalidated", "rejected")
        )
        if approval is None:
            raise ConflictError("approval_missing", "No approval exists for the current plan.")
        if approval.status == "consumed":
            raise ConflictError("approval_consumed", "This approval has already been consumed.")
        if approval.status != "granted":
            raise ConflictError("approval_missing", "No granted approval covers this plan.")
        if self.expire_approval_if_lapsed(task, plan, approval):
            raise ExpiredError("This approval has expired.")
        if approval.action_set_hash != plan.action_set_hash:
            self._apply(
                [
                    (
                        "update",
                        "approvals",
                        {"id": approval.id, "status": "granted"},
                        {"status": "invalidated"},
                        1,
                    ),
                    self._event_stmt(
                        owner_user_id=task.owner_user_id,
                        project_id=task.project_id,
                        session_id=task.session_id,
                        task_id=task.id,
                        plan_id=plan.id,
                        approval_id=approval.id,
                        event_type="approval.invalidated",
                        actor="system",
                        payload={"reason": "plan_hash_mismatch"},
                    ),
                ]
            )
            raise ConflictError(
                "plan_hash_mismatch", "The plan changed after approval was granted."
            )
        if task.status != "approved":
            raise ConflictError("task_not_approved", "The task is not in an approved state.")
        now = _now_iso()
        action_count = len(plan.plan_data().get("actions", []))
        self._apply(
            [
                (
                    "update",
                    "approvals",
                    {"id": approval.id, "status": "granted"},
                    {"status": "consumed", "consumed_at": now},
                    1,
                ),
                (
                    "update",
                    "tasks",
                    {"id": task.id, "status": "approved"},
                    {"status": "executing", "updated_at": now},
                    1,
                ),
                self._event_stmt(
                    owner_user_id=task.owner_user_id,
                    project_id=task.project_id,
                    session_id=task.session_id,
                    task_id=task.id,
                    plan_id=plan.id,
                    approval_id=approval.id,
                    event_type="approval.consumed",
                    actor="executor",
                    payload={"plan_version": plan.version},
                ),
                self._event_stmt(
                    owner_user_id=task.owner_user_id,
                    project_id=task.project_id,
                    session_id=task.session_id,
                    task_id=task.id,
                    plan_id=plan.id,
                    approval_id=approval.id,
                    event_type="execution.started",
                    actor="executor",
                    payload={"plan_version": plan.version, "action_count": action_count},
                ),
            ]
        )
        consumed = self.get_approval(task.owner_user_id, approval.id)
        assert consumed is not None
        return plan, consumed

    def cancel_task(self, task: TaskRecord, *, actor: str = "user") -> TaskRecord:
        """Cancel from any non-terminal state (§5.1): invalidate live
        approvals, mark running executions cancelled, record events."""
        statements: list[_Statement] = [
            (
                "update",
                "tasks",
                {"id": task.id, "status": task.status},
                {"status": "cancelled", "updated_at": _now_iso()},
                1,
            )
        ]
        running = [
            e
            for e in self.list_tool_executions(task.owner_user_id, task.id)
            if e.status == "running"
        ]
        for execution in running:
            statements.append(
                (
                    "update",
                    "tool_executions",
                    {"id": execution.id},
                    {"status": "cancelled", "finished_at": _now_iso()},
                    None,
                )
            )
        if task.current_plan_id:
            plan = self.get_plan(task.owner_user_id, task.current_plan_id)
            if plan is not None and plan.status in ("pending_approval", "approved"):
                statements.append(
                    ("update", "plans", {"id": plan.id}, {"status": "superseded"}, None)
                )
            for approval in self.list_approvals(task.owner_user_id, task.id):
                if approval.status in ("pending", "granted"):
                    statements.append(
                        (
                            "update",
                            "approvals",
                            {"id": approval.id},
                            {"status": "invalidated"},
                            None,
                        )
                    )
                    statements.append(
                        self._event_stmt(
                            owner_user_id=task.owner_user_id,
                            project_id=task.project_id,
                            session_id=task.session_id,
                            task_id=task.id,
                            plan_id=approval.plan_id,
                            approval_id=approval.id,
                            event_type="approval.invalidated",
                            actor="system",
                            payload={"reason": "task_cancelled"},
                        )
                    )
        if running:
            statements.append(
                self._event_stmt(
                    owner_user_id=task.owner_user_id,
                    project_id=task.project_id,
                    session_id=task.session_id,
                    task_id=task.id,
                    plan_id=task.current_plan_id,
                    event_type="execution.cancelled",
                    actor=actor,
                    payload={
                        "in_flight_actions": [e.action_id for e in running],
                    },
                )
            )
        statements.append(
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=task.current_plan_id,
                event_type="task.cancelled",
                actor=actor,
                payload={},
            )
        )
        self._apply(statements)
        updated = self.get_task(task.owner_user_id, task.id)
        assert updated is not None
        return updated

    # -- tool executions / file changes / test runs -----------------------------

    def create_tool_execution(self, values: dict[str, Any]) -> ToolExecutionRecord:
        return _record(ToolExecutionRecord, self._insert("tool_executions", values))

    def update_tool_execution(self, execution_id: str, values: dict[str, Any]) -> None:
        self._update("tool_executions", {"id": execution_id}, values)

    def get_tool_execution(
        self, owner_user_id: str, execution_id: str
    ) -> ToolExecutionRecord | None:
        row = self._row(
            "tool_executions", {"id": execution_id, "owner_user_id": owner_user_id}
        )
        return _record(ToolExecutionRecord, row) if row else None

    def list_tool_executions(
        self, owner_user_id: str, task_id: str, plan_id: str | None = None
    ) -> list[ToolExecutionRecord]:
        where: dict[str, Any] = {"task_id": task_id, "owner_user_id": owner_user_id}
        if plan_id:
            where["plan_id"] = plan_id
        rows = self._rows("tool_executions", where, order_by="started_at")
        return [_record(ToolExecutionRecord, r) for r in rows]

    def list_file_changes(
        self, owner_user_id: str, task_id: str, plan_id: str | None = None
    ) -> list[FileChangeRecord]:
        where: dict[str, Any] = {"task_id": task_id, "owner_user_id": owner_user_id}
        if plan_id:
            where["plan_id"] = plan_id
        rows = self._rows("file_changes", where, order_by="created_at")
        return [_record(FileChangeRecord, r) for r in rows]

    def update_file_change_status(self, change_id: str, status: str) -> None:
        self._update(
            "file_changes", {"id": change_id}, {"status": status, "updated_at": _now_iso()}
        )

    def mark_file_change_applied(
        self, *, task: TaskRecord, change: FileChangeRecord, applied_diff: str
    ) -> None:
        """Phase 2: an approved change was applied to the workspace —
        status + the real measured diff + the file.applied event commit
        together."""
        statements: list[_Statement] = [
            (
                "update",
                "file_changes",
                {"id": change.id, "status": "approved"},
                {
                    "status": "applied",
                    "applied_diff": applied_diff,
                    "updated_at": _now_iso(),
                },
                1,
            ),
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=change.plan_id,
                event_type="file.applied",
                actor="executor",
                payload={
                    "file_change_id": change.id,
                    "file_path": change.file_path,
                    "status": "applied",
                },
            ),
        ]
        self._apply(statements)

    # -- Phase 2: workspaces, checkpoints, restore plans, memory ------------

    def create_workspace(self, values: dict[str, Any]) -> TaskWorkspaceRecord:
        return _record(TaskWorkspaceRecord, self._insert("task_workspaces", values))

    def get_workspace(self, owner_user_id: str, task_id: str) -> TaskWorkspaceRecord | None:
        row = self._row(
            "task_workspaces", {"task_id": task_id, "owner_user_id": owner_user_id}
        )
        return _record(TaskWorkspaceRecord, row) if row else None

    def set_workspace_status(self, workspace_id: str, status: str) -> None:
        self._update(
            "task_workspaces",
            {"id": workspace_id},
            {"status": status, "updated_at": _now_iso()},
        )

    def create_checkpoint(
        self, *, task: TaskRecord, values: dict[str, Any]
    ) -> CheckpointRecord:
        """Insert a checkpoint with its checkpoint.created event."""
        statements: list[_Statement] = [
            ("insert", "checkpoints", values),
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=values["plan_id"],
                event_type="checkpoint.created",
                actor="executor",
                payload={
                    "checkpoint_id": values["id"],
                    "manifest_hash": values["manifest_hash"],
                    "file_count": len(json.loads(values["manifest_json"])),
                },
            ),
        ]
        self._apply(statements)
        record = self.get_checkpoint(task.owner_user_id, str(values["id"]))
        assert record is not None
        return record

    def get_checkpoint(
        self, owner_user_id: str, checkpoint_id: str
    ) -> CheckpointRecord | None:
        row = self._row(
            "checkpoints", {"id": checkpoint_id, "owner_user_id": owner_user_id}
        )
        return _record(CheckpointRecord, row) if row else None

    def list_checkpoints(
        self, owner_user_id: str, task_id: str
    ) -> list[CheckpointRecord]:
        rows = self._rows(
            "checkpoints",
            {"task_id": task_id, "owner_user_id": owner_user_id},
            order_by="created_at",
        )
        return [_record(CheckpointRecord, r) for r in rows]

    def mark_checkpoint_restored(
        self,
        *,
        task: TaskRecord,
        checkpoint: CheckpointRecord,
        plan: PlanRecord,
        approval: ApprovalRecord,
        restored_files: list[str],
        removed_files: list[str],
        recovery: bool,
    ) -> CheckpointRecord:
        """Commit a restore: checkpoint marked restored, the changes it
        protected (applied under the checkpoint's plan) marked
        reverted, and the checkpoint.restored (+ recovery.taken when
        this restore answers a failed verification) events — one
        bundle."""
        now = _now_iso()
        statements: list[_Statement] = [
            (
                "update",
                "checkpoints",
                {"id": checkpoint.id, "status": "active"},
                {"status": "restored", "restored_at": now},
                1,
            )
        ]
        for change in self.list_file_changes(
            task.owner_user_id, task.id, plan_id=checkpoint.plan_id
        ):
            if change.status == "applied":
                statements.append(
                    (
                        "update",
                        "file_changes",
                        {"id": change.id},
                        {"status": "reverted", "updated_at": now},
                        None,
                    )
                )
        statements.append(
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=plan.id,
                approval_id=approval.id,
                event_type="checkpoint.restored",
                actor="executor",
                payload={
                    "checkpoint_id": checkpoint.id,
                    "manifest_hash": checkpoint.manifest_hash,
                    "restored_files": restored_files,
                    "removed_files": removed_files,
                },
            )
        )
        if recovery:
            statements.append(
                self._event_stmt(
                    owner_user_id=task.owner_user_id,
                    project_id=task.project_id,
                    session_id=task.session_id,
                    task_id=task.id,
                    plan_id=plan.id,
                    approval_id=approval.id,
                    event_type="recovery.taken",
                    actor="executor",
                    payload={"path": "checkpoint_restore", "checkpoint_id": checkpoint.id},
                )
            )
        self._apply(statements)
        record = self.get_checkpoint(task.owner_user_id, checkpoint.id)
        assert record is not None
        return record

    def persist_restore_plan(
        self, *, task: TaskRecord, plan_values: dict[str, Any], checkpoint_id: str
    ) -> PlanRecord:
        """Persist a single-action restore plan and make it the task's
        current plan (the approval itself is issued by the approval
        engine right after, exactly as for planner-made plans)."""
        statements: list[_Statement] = [
            ("insert", "plans", plan_values),
            (
                "update",
                "tasks",
                {"id": task.id},
                {"current_plan_id": plan_values["id"], "updated_at": _now_iso()},
                None,
            ),
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=plan_values["id"],
                event_type="plan.generated",
                actor="user",
                payload={
                    "version": plan_values["version"],
                    "action_set_hash": plan_values["action_set_hash"],
                    "kind": "restore",
                    "checkpoint_id": checkpoint_id,
                },
            ),
        ]
        self._apply(statements)
        plan = self.get_plan(task.owner_user_id, plan_values["id"])
        assert plan is not None
        return plan

    # -- memory records (Project DNA lives here, category project_dna) -------

    # -- architecture intelligence (Rev 2.0 Capability 1) ------------

    def create_architecture_job(
        self, values: dict[str, Any]
    ) -> ArchitectureJobRecord:
        return _record(
            ArchitectureJobRecord, self._insert("architecture_jobs", values)
        )

    def get_architecture_job(
        self, owner_user_id: str, job_id: str
    ) -> ArchitectureJobRecord | None:
        row = self._row(
            "architecture_jobs", {"id": job_id, "owner_user_id": owner_user_id}
        )
        return _record(ArchitectureJobRecord, row) if row else None

    def latest_architecture_job(
        self, owner_user_id: str, project_id: str
    ) -> ArchitectureJobRecord | None:
        rows = self._rows(
            "architecture_jobs",
            {"project_id": project_id, "owner_user_id": owner_user_id},
            order_by="created_at",
            desc=True,
            limit=1,
        )
        return _record(ArchitectureJobRecord, rows[0]) if rows else None

    def update_architecture_job(self, job_id: str, values: dict[str, Any]) -> None:
        values = {**values, "updated_at": _now_iso()}
        self._update("architecture_jobs", {"id": job_id}, values)

    def next_snapshot_version(self, project_id: str, link_id: str) -> int:
        rows = self._rows(
            "architecture_snapshots",
            {"project_id": project_id, "link_id": link_id},
            order_by="version",
            desc=True,
            limit=1,
        )
        return int(rows[0]["version"]) + 1 if rows else 1

    def create_architecture_snapshot_bundle(
        self,
        *,
        snapshot: dict[str, Any],
        symbols: list[dict[str, Any]],
        edges: list[dict[str, Any]],
    ) -> ArchitectureSnapshotRecord:
        """Persist one scan atomically: snapshot row + its symbol and
        edge rows land together or not at all."""
        statements: list[_Statement] = [("insert", "architecture_snapshots", snapshot)]
        statements += [("insert", "code_symbols", row) for row in symbols]
        statements += [("insert", "dependency_edges", row) for row in edges]
        self._apply(statements)
        record = self.get_architecture_snapshot(
            str(snapshot["owner_user_id"]), str(snapshot["id"])
        )
        assert record is not None
        return record

    def get_architecture_snapshot(
        self, owner_user_id: str, snapshot_id: str
    ) -> ArchitectureSnapshotRecord | None:
        row = self._row(
            "architecture_snapshots",
            {"id": snapshot_id, "owner_user_id": owner_user_id},
        )
        return _record(ArchitectureSnapshotRecord, row) if row else None

    def get_latest_architecture_snapshot(
        self,
        owner_user_id: str,
        project_id: str,
        link_id: str | None = None,
    ) -> ArchitectureSnapshotRecord | None:
        where: dict[str, Any] = {
            "project_id": project_id,
            "owner_user_id": owner_user_id,
        }
        if link_id is not None:
            where["link_id"] = link_id
        rows = self._rows(
            "architecture_snapshots", where, order_by="version", desc=True, limit=1
        )
        return _record(ArchitectureSnapshotRecord, rows[0]) if rows else None

    def list_code_symbols(
        self,
        owner_user_id: str,
        snapshot_id: str,
        *,
        query: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[CodeSymbolRecord], int]:
        rows = self._rows(
            "code_symbols",
            {"snapshot_id": snapshot_id, "owner_user_id": owner_user_id},
            order_by="file_path",
        )
        if query:
            needle = query.lower()
            rows = [
                r
                for r in rows
                if needle in str(r["name"]).lower()
                or needle in str(r["qualified_name"]).lower()
            ]
        total = len(rows)
        return (
            [_record(CodeSymbolRecord, r) for r in rows[offset : offset + limit]],
            total,
        )

    def list_dependency_edges(
        self, owner_user_id: str, snapshot_id: str
    ) -> list[DependencyEdgeRecord]:
        rows = self._rows(
            "dependency_edges",
            {"snapshot_id": snapshot_id, "owner_user_id": owner_user_id},
            order_by="source_path",
        )
        return [_record(DependencyEdgeRecord, r) for r in rows]

    def create_impact_report(self, values: dict[str, Any]) -> ImpactReportRecord:
        return _record(ImpactReportRecord, self._insert("impact_reports", values))

    def get_impact_report(
        self, owner_user_id: str, report_id: str
    ) -> ImpactReportRecord | None:
        row = self._row(
            "impact_reports", {"id": report_id, "owner_user_id": owner_user_id}
        )
        return _record(ImpactReportRecord, row) if row else None

    def latest_impact_report(
        self,
        owner_user_id: str,
        *,
        project_id: str | None = None,
        task_id: str | None = None,
        plan_id: str | None = None,
    ) -> ImpactReportRecord | None:
        where: dict[str, Any] = {"owner_user_id": owner_user_id}
        if project_id is not None:
            where["project_id"] = project_id
        if task_id is not None:
            where["task_id"] = task_id
        if plan_id is not None:
            where["plan_id"] = plan_id
        rows = self._rows(
            "impact_reports", where, order_by="created_at", desc=True, limit=1
        )
        return _record(ImpactReportRecord, rows[0]) if rows else None

    # -- visual test runs (Rev 2.0 Capability 6, T11) ---------------------

    def create_visual_run(self, values: dict[str, Any]) -> VisualTestRunRecord:
        return _record(VisualTestRunRecord, self._insert("visual_test_runs", values))

    def get_visual_run(
        self, owner_user_id: str, run_id: str
    ) -> VisualTestRunRecord | None:
        row = self._row(
            "visual_test_runs", {"id": run_id, "owner_user_id": owner_user_id}
        )
        return _record(VisualTestRunRecord, row) if row else None

    def list_visual_runs(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        limit: int,
        offset: int,
    ) -> tuple[list[VisualTestRunRecord], int]:
        where = {"owner_user_id": owner_user_id, "project_id": project_id}
        total = self._count("visual_test_runs", where)
        rows = self._rows(
            "visual_test_runs",
            where,
            order_by="created_at",
            desc=True,
            limit=limit,
            offset=offset,
        )
        return [_record(VisualTestRunRecord, r) for r in rows], total

    def update_visual_run(
        self, owner_user_id: str, run_id: str, values: dict[str, Any]
    ) -> None:
        self._update(
            "visual_test_runs", {"id": run_id, "owner_user_id": owner_user_id}, values
        )

    # -- lab experiments (Rev 2.0 Capability 9, T13) ----------------------

    def create_lab_experiment(self, values: dict[str, Any]) -> LabExperimentRecord:
        return _record(LabExperimentRecord, self._insert("lab_experiments", values))

    def get_lab_experiment(
        self, owner_user_id: str, experiment_id: str
    ) -> LabExperimentRecord | None:
        row = self._row(
            "lab_experiments", {"id": experiment_id, "owner_user_id": owner_user_id}
        )
        return _record(LabExperimentRecord, row) if row else None

    def list_lab_experiments(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        limit: int,
        offset: int,
    ) -> tuple[list[LabExperimentRecord], int]:
        where = {"owner_user_id": owner_user_id, "project_id": project_id}
        total = self._count("lab_experiments", where)
        rows = self._rows(
            "lab_experiments",
            where,
            order_by="created_at",
            desc=True,
            limit=limit,
            offset=offset,
        )
        return [_record(LabExperimentRecord, r) for r in rows], total

    def update_lab_experiment(
        self, owner_user_id: str, experiment_id: str, values: dict[str, Any]
    ) -> None:
        self._update(
            "lab_experiments", {"id": experiment_id, "owner_user_id": owner_user_id}, values
        )

    # -- plugins (Rev 2.0 Capability 10, T14) ----------------------------

    def create_plugin_registration(
        self, values: dict[str, Any]
    ) -> PluginRegistrationRecord:
        return _record(
            PluginRegistrationRecord, self._insert("plugin_registrations", values)
        )

    def get_plugin_registration(
        self, owner_user_id: str, plugin_id: str
    ) -> PluginRegistrationRecord | None:
        row = self._row(
            "plugin_registrations", {"id": plugin_id, "owner_user_id": owner_user_id}
        )
        return _record(PluginRegistrationRecord, row) if row else None

    def get_plugin_by_slug(
        self, owner_user_id: str, slug: str
    ) -> PluginRegistrationRecord | None:
        row = self._row(
            "plugin_registrations", {"slug": slug, "owner_user_id": owner_user_id}
        )
        return _record(PluginRegistrationRecord, row) if row else None

    def list_plugin_registrations(
        self, owner_user_id: str
    ) -> list[PluginRegistrationRecord]:
        rows = self._rows(
            "plugin_registrations",
            {"owner_user_id": owner_user_id},
            order_by="created_at",
            desc=True,
            limit=200,
            offset=0,
        )
        return [_record(PluginRegistrationRecord, r) for r in rows]

    def update_plugin_registration(
        self, owner_user_id: str, plugin_id: str, values: dict[str, Any]
    ) -> None:
        self._update(
            "plugin_registrations",
            {"id": plugin_id, "owner_user_id": owner_user_id},
            values,
        )

    def delete_plugin_registration(self, owner_user_id: str, plugin_id: str) -> None:
        self._delete("plugin_permissions", {"plugin_id": plugin_id})
        self._delete(
            "plugin_registrations", {"id": plugin_id, "owner_user_id": owner_user_id}
        )

    def create_plugin_permission(self, values: dict[str, Any]) -> PluginPermissionRecord:
        return _record(PluginPermissionRecord, self._insert("plugin_permissions", values))

    def list_plugin_permissions(self, plugin_id: str) -> list[PluginPermissionRecord]:
        rows = self._rows(
            "plugin_permissions",
            {"plugin_id": plugin_id},
            order_by="tool_name",
            desc=False,
            limit=200,
            offset=0,
        )
        return [_record(PluginPermissionRecord, r) for r in rows]

    def set_plugin_permission_granted(
        self, plugin_id: str, tool_name: str, *, granted: bool
    ) -> None:
        self._update(
            "plugin_permissions",
            {"plugin_id": plugin_id, "tool_name": tool_name},
            {"granted": granted},
        )

    def get_visual_baseline(
        self,
        owner_user_id: str,
        project_id: str,
        *,
        target_url: str,
        viewport: str,
    ) -> VisualTestRunRecord | None:
        rows = self._rows(
            "visual_test_runs",
            {
                "owner_user_id": owner_user_id,
                "project_id": project_id,
                "target_url": target_url,
                "viewport": viewport,
                "is_baseline": 1,
            },
            order_by="created_at",
            desc=True,
            limit=1,
        )
        return _record(VisualTestRunRecord, rows[0]) if rows else None

    def set_visual_baseline(
        self, owner_user_id: str, run: VisualTestRunRecord
    ) -> VisualTestRunRecord:
        """Designate ``run`` as the baseline for its (project, target,
        viewport): any previous baseline for that triple is cleared in
        the same operation."""
        siblings = self._rows(
            "visual_test_runs",
            {
                "owner_user_id": owner_user_id,
                "project_id": run.project_id,
                "target_url": run.target_url,
                "viewport": run.viewport,
                "is_baseline": 1,
            },
        )
        for sibling in siblings:
            if sibling["id"] != run.id:
                self._update(
                    "visual_test_runs",
                    {"id": sibling["id"], "owner_user_id": owner_user_id},
                    {"is_baseline": 0},
                )
        self._update(
            "visual_test_runs",
            {"id": run.id, "owner_user_id": owner_user_id},
            {"is_baseline": 1},
        )
        updated = self.get_visual_run(owner_user_id, run.id)
        assert updated is not None
        return updated

    # -- specialist agents (Rev 2.0 Capability 8, T12) ----------------

    def ensure_specialist_definitions(self) -> list[AgentDefinitionRecord]:
        """Seed the built-in specialist definitions (idempotent).

        Definitions are data: the five built-ins are inserted once,
        keyed by slug, with their tool subsets validated against the
        live registry — a subset naming an unknown/disabled tool (or
        restore-checkpoint) fails loudly here, never at runtime."""
        import uuid as _uuid

        from packages.agent_engine.specialists import (
            BUILTIN_SPECIALISTS,
            validate_subset,
        )

        now = _now_iso()
        for spec in BUILTIN_SPECIALISTS:
            existing = self._row("agent_definitions", {"slug": spec["slug"]})
            if existing is not None:
                continue
            allowed = validate_subset(list(spec["allowed_tools"]))
            self._insert(
                "agent_definitions",
                {
                    "id": str(_uuid.uuid4()),
                    "name": spec["name"],
                    "slug": spec["slug"],
                    "description": spec["description"],
                    "system_prompt_scope": spec["system_prompt_scope"],
                    "allowed_tools_json": json.dumps(allowed),
                    "model_preference": spec["model_preference"],
                    "enabled": 1,
                    "is_builtin": 1,
                    "created_at": now,
                    "updated_at": now,
                },
            )
        return self.list_agent_definitions()

    def list_agent_definitions(
        self, *, enabled_only: bool = False
    ) -> list[AgentDefinitionRecord]:
        where: dict[str, Any] = {"enabled": 1} if enabled_only else {}
        rows = self._rows("agent_definitions", where, order_by="slug")
        return [_record(AgentDefinitionRecord, r) for r in rows]

    def get_agent_definition(self, definition_id: str) -> AgentDefinitionRecord | None:
        row = self._row("agent_definitions", {"id": definition_id})
        return _record(AgentDefinitionRecord, row) if row else None

    def get_agent_definition_by_slug(self, slug: str) -> AgentDefinitionRecord | None:
        row = self._row("agent_definitions", {"slug": slug})
        return _record(AgentDefinitionRecord, row) if row else None

    def create_agent_assignment(
        self, values: dict[str, Any]
    ) -> AgentAssignmentRecord:
        return _record(AgentAssignmentRecord, self._insert("agent_assignments", values))

    def get_agent_assignment(
        self, owner_user_id: str, assignment_id: str
    ) -> AgentAssignmentRecord | None:
        row = self._row(
            "agent_assignments", {"id": assignment_id, "owner_user_id": owner_user_id}
        )
        return _record(AgentAssignmentRecord, row) if row else None

    def list_agent_assignments(
        self, owner_user_id: str, task_id: str
    ) -> list[AgentAssignmentRecord]:
        rows = self._rows(
            "agent_assignments",
            {"owner_user_id": owner_user_id, "task_id": task_id},
            order_by="created_at",
            desc=True,
        )
        return [_record(AgentAssignmentRecord, r) for r in rows]

    def update_agent_assignment(
        self, owner_user_id: str, assignment_id: str, values: dict[str, Any]
    ) -> None:
        self._update(
            "agent_assignments",
            {"id": assignment_id, "owner_user_id": owner_user_id},
            {**values, "updated_at": _now_iso()},
        )

    def get_memory_record(
        self, owner_user_id: str, project_id: str, category: str
    ) -> MemoryRecord | None:
        row = self._row(
            "memory_records",
            {
                "project_id": project_id,
                "category": category,
                "owner_user_id": owner_user_id,
            },
        )
        return _record(MemoryRecord, row) if row else None

    def upsert_memory_record(self, values: dict[str, Any]) -> MemoryRecord:
        existing = self.get_memory_record(
            values["owner_user_id"], values["project_id"], values["category"]
        )
        if existing is not None:
            self._update(
                "memory_records",
                {"id": existing.id},
                {
                    "content": values["content"],
                    "source_task_id": values.get("source_task_id"),
                    "updated_at": _now_iso(),
                },
            )
            record = self.get_memory_record(
                values["owner_user_id"], values["project_id"], values["category"]
            )
            assert record is not None
            return record
        return _record(MemoryRecord, self._insert("memory_records", values))

    def list_memory_records(
        self, owner_user_id: str, project_id: str
    ) -> list[MemoryRecord]:
        rows = self._rows(
            "memory_records",
            {"project_id": project_id, "owner_user_id": owner_user_id},
            order_by="updated_at",
            desc=True,
        )
        return [_record(MemoryRecord, r) for r in rows]

    def create_test_run(
        self, *, task: TaskRecord, values: dict[str, Any]
    ) -> TestRunRecord:
        statements: list[_Statement] = [
            ("insert", "test_runs", values),
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=values["plan_id"],
                tool_execution_id=values.get("tool_execution_id"),
                event_type="test.started",
                actor="executor",
                payload={"test_run_id": values["id"], "command": values["command"]},
            ),
        ]
        self._apply(statements)
        row = self._row("test_runs", {"id": values["id"]})
        assert row is not None
        return _record(TestRunRecord, row)

    def finish_test_run(
        self, *, task: TaskRecord, run_id: str, values: dict[str, Any]
    ) -> TestRunRecord:
        statements: list[_Statement] = [
            ("update", "test_runs", {"id": run_id}, values, 1),
            self._event_stmt(
                owner_user_id=task.owner_user_id,
                project_id=task.project_id,
                session_id=task.session_id,
                task_id=task.id,
                plan_id=values.get("plan_id") or task.current_plan_id,
                event_type="test.completed",
                actor="executor",
                payload={
                    "test_run_id": run_id,
                    "status": values.get("status"),
                    "exit_code": values.get("exit_code"),
                },
            ),
        ]
        # plan_id is not an updatable column on test_runs; keep it out of the update.
        update_values = {k: v for k, v in values.items() if k != "plan_id"}
        statements[0] = ("update", "test_runs", {"id": run_id}, update_values, 1)
        self._apply(statements)
        row = self._row("test_runs", {"id": run_id})
        assert row is not None
        return _record(TestRunRecord, row)

    def list_test_runs(self, owner_user_id: str, task_id: str) -> list[TestRunRecord]:
        rows = self._rows(
            "test_runs",
            {"task_id": task_id, "owner_user_id": owner_user_id},
            order_by="started_at",
        )
        return [_record(TestRunRecord, r) for r in rows]

    # -- events (append-only) ------------------------------------------------------

    def append_event(self, **kwargs: Any) -> AuditEventRecord:
        row = self._insert("audit_events", _event_values(**kwargs))
        return _record(AuditEventRecord, row)

    def list_events(
        self,
        owner_user_id: str,
        task_id: str,
        *,
        after_seq: int = 0,
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[list[AuditEventRecord], int]:
        rows = self._rows(
            "audit_events",
            {"task_id": task_id, "owner_user_id": owner_user_id},
            order_by="seq",
        )
        rows = [r for r in rows if int(r["seq"]) > after_seq]
        total = len(rows)
        rows = rows[offset : offset + limit]
        return [_record(AuditEventRecord, r) for r in rows], total

    def audit_accessor_surface(self) -> list[str]:
        """The public method names touching audit_events (append-only test)."""
        return sorted(
            name
            for name in dir(self)
            if not name.startswith("_") and ("event" in name or "audit" in name)
        )

    # -- models mirror --------------------------------------------------------------

    def list_models(self) -> list[ModelRecord]:
        rows = self._rows("models", {}, order_by="created_at")
        return [_record(ModelRecord, r) for r in rows]

    def upsert_model(self, values: dict[str, Any]) -> ModelRecord:
        existing = self._row(
            "models", {"provider": values["provider"], "model_id": values["model_id"]}
        )
        if existing:
            updates = {k: v for k, v in values.items() if k != "id"}
            updates["updated_at"] = _now_iso()
            self._update("models", {"id": existing["id"]}, updates)
            row = self._row("models", {"id": existing["id"]})
        else:
            row = self._insert("models", values)
        assert row is not None
        return _record(ModelRecord, row)

    # -- idempotency -------------------------------------------------------------------

    def get_idempotency(
        self, owner_user_id: str, endpoint: str, key: str
    ) -> IdempotencyRecord | None:
        row = self._row(
            "idempotency_keys",
            {"owner_user_id": owner_user_id, "endpoint": endpoint, "key": key},
        )
        return _record(IdempotencyRecord, row) if row else None

    def save_idempotency(self, values: dict[str, Any]) -> None:
        existing = self.get_idempotency(values["owner_user_id"], values["endpoint"], values["key"])
        if existing is None:
            self._insert("idempotency_keys", values)


def build_task_store(backend: Any) -> TaskStore:
    return TaskStore(backend)


def get_task_store(request: Any) -> TaskStore:
    """The app's task store, lazily built over the shared persistence backend."""
    existing = getattr(request.app.state, "task_store", None)
    if existing is not None:
        return cast("TaskStore", existing)
    from apps.api.core import quota

    usage_store = quota.get_store(request)
    store = TaskStore(usage_store.backend)
    request.app.state.task_store = store
    return store


__all__ = [
    "ApprovalRecord",
    "ArchitectureJobRecord",
    "ArchitectureSnapshotRecord",
    "AuditEventRecord",
    "CodeSymbolRecord",
    "DependencyEdgeRecord",
    "CheckpointRecord",
    "ConflictError",
    "ExpiredError",
    "FileChangeRecord",
    "IdempotencyRecord",
    "MemoryRecord",
    "ModelRecord",
    "NotFoundError",
    "PlanRecord",
    "ProjectRecord",
    "RepositoryLinkRecord",
    "SessionRecord",
    "TaskRecord",
    "TaskStore",
    "TaskStoreError",
    "TaskWorkspaceRecord",
    "TestRunRecord",
    "ToolExecutionRecord",
    "build_task_store",
    "get_task_store",
]
