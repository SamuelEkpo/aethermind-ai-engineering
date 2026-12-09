"""Phase 2 engine set — checkpoints, apply-patch, restore, Debugging
Lab and Project DNA, at store/executor level with a deterministic
sandbox double (no network, no real code execution).

Release gates proven here (Architecture Revision 2.0 §2/§3):

- no file is modified without a granted, unexpired, hash-matching
  approval (no-approval and hash-mismatch refusals);
- a checkpoint is created before EVERY protected modification batch
  and creation/restoration land in the audit log, in order;
- restore is per-change-set: unrelated uncommitted work in the tree
  survives it (no wholesale reset, ever);
- a debug task whose error does not reproduce applies nothing and
  says so, with evidence.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from apps.api.core import persistence
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.sandbox import BuildOutcome, SandboxProvider
from apps.api.core.task_store import ConflictError, TaskStore
from packages.agent_engine import approvals as approval_engine
from packages.agent_engine import dna as dna_module
from packages.agent_engine import executor as executor_module
from packages.agent_engine import planner as planner_module
from packages.agent_engine import workspace as workspace_module
from packages.code_intelligence import RepoIndex

OWNER = "user-1"
NOW = "2026-12-09T00:00:00+00:00"

APP_PY = "def add(a, b):\n    return a + b\n"
BROKEN_APP_PY = "def add(a, b):\n    return a - b\n"
TEST_PY = "from app import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
PYPROJECT = (
    '[project]\nname = "alpha"\nversion = "0.1.0"\ndependencies = [\n'
    '    "fastapi>=0.1",\n    "pytest",\n]\n'
)

COMMENT_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a + b
+    return a + b  # addition
"""

BREAKING_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a + b
+    return a - b
"""

FIX_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a - b
+    return a + b
"""


def _plan_json(diff: str, *, debug: bool = False) -> str:
    actions: list[dict[str, Any]] = []
    if debug:
        actions.append(
            {"action_id": "x0", "step_id": "s1", "tool": "run-test",
             "arguments": {"command": "pytest"}, "rationale": "Reproduce the failure."}
        )
    actions.append(
        {"action_id": "x1", "step_id": "s1", "tool": "apply-patch",
         "arguments": {}, "rationale": "Apply the change to the workspace."}
    )
    actions.append(
        {"action_id": "x2", "step_id": "s1", "tool": "run-test",
         "arguments": {"command": "pytest"}, "rationale": "Verify."}
    )
    body: dict[str, Any] = {
        "summary": "Change add() and verify.",
        "steps": [{"id": "s1", "title": "Change + verify", "detail": ""}],
        "actions": actions,
        "patches": [{"path": "app.py", "diff": diff, "summary": "edit add()"}],
    }
    if debug:
        body["root_cause"] = "add() subtracts instead of adding."
    return json.dumps(body)


class ContentStubProvider(SandboxProvider):
    """Deterministic sandbox double: the test command fails iff any
    file in the tree still contains the broken implementation."""

    name = "stub"
    isolation = "test double — no customer code executed"

    def available(self) -> tuple[bool, str]:
        return True, ""

    def execute(self, *, files: dict[str, str], stack: str, tool: Any, plan: Any,
                build_timeout_seconds: int, install_timeout_seconds: int) -> BuildOutcome:
        broken = any("return a - b" in text for text in files.values())
        return BuildOutcome(
            status="failed" if broken else "passed",
            stack=stack or "python",
            log_tail="1 failed" if broken else "1 passed",
            commands=["pytest"],
            sandbox="stub",
            isolation=self.isolation,
        )


def _repo(tmp_path: Path, files: dict[str, str]) -> IngestedRepo:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    index = RepoIndex.build(tmp_path)
    return IngestedRepo(
        repo_id="repo-1", git_url="https://example.com/r.git", root=tmp_path,
        size_bytes=128, index=index, source="public",
    )


def _task(store: TaskStore, *, kind: str = "feature", description: str = "Change add()") -> Any:
    store.create_project(
        {"id": "p1", "owner_user_id": OWNER, "name": "P", "description": None,
         "default_runtime": "cloud", "status": "active", "created_at": NOW, "updated_at": NOW}
    )
    store.create_session(
        {"id": "s1", "project_id": "p1", "owner_user_id": OWNER, "title": None,
         "status": "active", "created_at": NOW, "updated_at": NOW}
    )
    return store.create_task(
        {"id": "t1", "session_id": "s1", "project_id": "p1", "repository_id": "l1",
         "owner_user_id": OWNER, "description": description, "kind": kind,
         "status": "created", "current_plan_id": None, "failure_reason": None,
         "created_at": NOW, "updated_at": NOW}
    )


def _plan(store: TaskStore, repo: IngestedRepo, reply: str, captured: list[str] | None = None) -> Any:
    async def complete(prompt: str) -> str:
        if captured is not None:
            captured.append(prompt)
        return reply

    task = store.get_task(OWNER, "t1")
    return asyncio.run(
        planner_module.run_planning(
            store, task=task, repo=repo, complete=complete,
            charge=lambda: None, model_name="double",
        )
    )


def _grant_pending(store: TaskStore) -> Any:
    task = store.get_task(OWNER, "t1")
    assert task is not None and task.current_plan_id
    plan = store.get_plan(OWNER, task.current_plan_id)
    assert plan is not None
    approval = store.approval_for_plan(plan.id, ("pending",))
    assert approval is not None
    return approval_engine.grant(
        store, task=task, approval=approval, decided_by=OWNER, note=None
    )


def _execute(store: TaskStore, repo: IngestedRepo, root: Path) -> Any:
    task = store.get_task(OWNER, "t1")
    assert task is not None
    return asyncio.run(
        executor_module.execute_task(
            store, task=task, repo=repo, provider=ContentStubProvider(),
            workspace_root=root,
        )
    )


def _events(store: TaskStore) -> list[str]:
    events, _total = store.list_events(OWNER, "t1", limit=500)
    return [e.event_type for e in events]


def _workspace_file(root: Path, name: str) -> Path:
    return root / "task_workspaces" / OWNER / "t1" / name


def _setup_applied(tmp_path: Path) -> tuple[TaskStore, IngestedRepo, Path]:
    """Plan + grant + execute an apply; return (store, repo, ws root)."""
    store = TaskStore(persistence.InMemoryBackend())
    _task(store)
    repo = _repo(tmp_path / "src", {"app.py": APP_PY, "tests/test_app.py": TEST_PY})
    _plan(store, repo, _plan_json(COMMENT_DIFF))
    _grant_pending(store)
    root = tmp_path / "wsroot"
    _execute(store, repo, root)
    return store, repo, root


# ---------------------------------------------------------------------------
# Approval gates
# ---------------------------------------------------------------------------


def test_apply_refused_without_approval(tmp_path: Path) -> None:
    store = TaskStore(persistence.InMemoryBackend())
    _task(store)
    repo = _repo(tmp_path / "src", {"app.py": APP_PY, "tests/test_app.py": TEST_PY})
    _plan(store, repo, _plan_json(COMMENT_DIFF))
    root = tmp_path / "wsroot"
    with pytest.raises(ConflictError) as excinfo:
        _execute(store, repo, root)
    assert excinfo.value.code == "approval_missing"
    # Nothing was materialised, checkpointed or applied.
    assert store.get_workspace(OWNER, "t1") is None
    assert store.list_checkpoints(OWNER, "t1") == []
    assert not (root / "task_workspaces").exists()
    changes = store.list_file_changes(OWNER, "t1")
    assert changes and all(c.status == "proposed" for c in changes)


def test_hash_mismatch_refusal(tmp_path: Path) -> None:
    store = TaskStore(persistence.InMemoryBackend())
    _task(store)
    repo = _repo(tmp_path / "src", {"app.py": APP_PY, "tests/test_app.py": TEST_PY})
    plan = _plan(store, repo, _plan_json(COMMENT_DIFF))
    _grant_pending(store)
    # The plan changes after the grant: the approval no longer covers it.
    store._update("plans", {"id": plan.id}, {"action_set_hash": "f" * 64})
    root = tmp_path / "wsroot"
    with pytest.raises(ConflictError) as excinfo:
        _execute(store, repo, root)
    assert excinfo.value.code == "plan_hash_mismatch"
    assert store.get_workspace(OWNER, "t1") is None
    assert store.list_checkpoints(OWNER, "t1") == []
    changes = store.list_file_changes(OWNER, "t1")
    assert all(c.status == "approved" for c in changes)  # granted, never applied
    approval = store.approval_for_plan(plan.id, ("invalidated",))
    assert approval is not None


# ---------------------------------------------------------------------------
# Checkpoints + apply + restore
# ---------------------------------------------------------------------------


def test_checkpoint_apply_restore_roundtrip(tmp_path: Path) -> None:
    store, repo, root = _setup_applied(tmp_path)
    # Applied for real, with the measured diff recorded.
    changes = store.list_file_changes(OWNER, "t1")
    assert [c.status for c in changes] == ["applied"]
    assert changes[0].applied_diff is not None
    assert "# addition" in changes[0].applied_diff
    assert _workspace_file(root, "app.py").read_text() == "def add(a, b):\n    return a + b  # addition\n"
    # Checkpoint exists, taken BEFORE the apply, both in the audit log.
    checkpoints = store.list_checkpoints(OWNER, "t1")
    assert len(checkpoints) == 1
    checkpoint = checkpoints[0]
    manifest = {e["path"]: e["sha256"] for e in checkpoint.manifest()}
    import hashlib

    assert manifest["app.py"] == hashlib.sha256(APP_PY.encode()).hexdigest()
    types = _events(store)
    assert types.index("approval.consumed") < types.index("checkpoint.created")
    assert types.index("checkpoint.created") < types.index("file.applied")

    # Restore is itself approval-gated: executing the restore plan
    # before its grant is refused and changes nothing.
    task = store.get_task(OWNER, "t1")
    assert task is not None
    restore_plan = _make_restore_plan(store, task, checkpoint.id)
    with pytest.raises(ConflictError) as excinfo:
        _execute(store, repo, root)
    assert excinfo.value.code == "approval_missing"
    assert _workspace_file(root, "app.py").read_text() != APP_PY

    _grant_pending(store)
    _execute(store, repo, root)
    # Tree verified back to the pre-change state, hash by hash.
    hashes = workspace_module.tree_hashes(root / "task_workspaces" / OWNER / "t1")
    assert hashes["app.py"] == manifest["app.py"]
    assert store.get_checkpoint(OWNER, checkpoint.id).status == "restored"  # type: ignore[union-attr]
    assert store.list_file_changes(OWNER, "t1")[0].status == "reverted"
    assert "checkpoint.restored" in _events(store)
    assert restore_plan is not None


def _make_restore_plan(store: TaskStore, task: Any, checkpoint_id: str) -> Any:
    """The same construction the restore-request route performs."""
    import uuid

    from packages.agent_engine.approvals import action_set_hash

    action = {
        "action_id": "a1", "step_id": "s1", "tool": "restore-checkpoint",
        "permission": "P2", "arguments": {"checkpoint_id": checkpoint_id},
        "rationale": "test restore",
    }
    plan_data = {
        "summary": "Restore.", "steps": [{"id": "s1", "title": "Restore", "detail": ""}],
        "actions": [action], "inspection": None, "changes": [],
    }
    plan = store.persist_restore_plan(
        task=task,
        plan_values={
            "id": str(uuid.uuid4()), "task_id": task.id, "owner_user_id": OWNER,
            "version": store.next_plan_version(task.id), "status": "draft",
            "plan_json": json.dumps(plan_data, sort_keys=True),
            "action_set_hash": action_set_hash([action]),
            "model_provider": None, "model_id": None,
            "supersedes_plan_id": task.current_plan_id, "created_at": NOW,
        },
        checkpoint_id=checkpoint_id,
    )
    approval_engine.request_approval(store, task=task, plan=plan)
    return plan


def test_restore_preserves_unrelated_uncommitted_work(tmp_path: Path) -> None:
    """Rev 2.0 gate: restore is per-change-set. Files outside the
    change set — modified or newly added after the checkpoint — must
    survive a restore byte-for-byte."""
    store, repo, root = _setup_applied(tmp_path)
    checkpoint = store.list_checkpoints(OWNER, "t1")[0]
    # Unrelated uncommitted work appears in the tree after the apply.
    _workspace_file(root, "notes.txt").write_text("developer notes — do not lose\n")
    _workspace_file(root, "tests/test_app.py").write_text(TEST_PY + "\n# local tweak\n")
    task = store.get_task(OWNER, "t1")
    assert task is not None
    _make_restore_plan(store, task, checkpoint.id)
    _grant_pending(store)
    _execute(store, repo, root)
    # The change set was rolled back…
    assert _workspace_file(root, "app.py").read_text() == APP_PY
    # …and the unrelated work is untouched.
    assert _workspace_file(root, "notes.txt").read_text() == "developer notes — do not lose\n"
    assert _workspace_file(root, "tests/test_app.py").read_text() == TEST_PY + "\n# local tweak\n"


def test_apply_base_mismatch_fails_closed(tmp_path: Path) -> None:
    store = TaskStore(persistence.InMemoryBackend())
    _task(store)
    repo = _repo(tmp_path / "src", {"app.py": APP_PY, "tests/test_app.py": TEST_PY})
    _plan(store, repo, _plan_json(COMMENT_DIFF))
    _grant_pending(store)
    root = tmp_path / "wsroot"
    workspace = workspace_module.materialise_workspace(
        store, task=store.get_task(OWNER, "t1"), repo=repo, workspace_root=root  # type: ignore[arg-type]
    )
    # The workspace drifts from the snapshot the plan was based on.
    _workspace_file(root, "app.py").write_text("def add(a, b):\n    return 42\n")
    changes = store.list_file_changes(OWNER, "t1")
    with pytest.raises(workspace_module.WorkspaceError):
        workspace_module.apply_changes(
            workspace=workspace, workspace_root=root, changes=changes,
            snapshot_contents={"app.py": APP_PY, "tests/test_app.py": TEST_PY},
        )
    # Nothing was written: the drifted content stands, no partial apply.
    assert _workspace_file(root, "app.py").read_text() == "def add(a, b):\n    return 42\n"


def test_verification_failure_records_recovery(tmp_path: Path) -> None:
    store = TaskStore(persistence.InMemoryBackend())
    _task(store)
    repo = _repo(tmp_path / "src", {"app.py": APP_PY, "tests/test_app.py": TEST_PY})
    _plan(store, repo, _plan_json(BREAKING_DIFF))
    _grant_pending(store)
    root = tmp_path / "wsroot"
    _execute(store, repo, root)
    task = store.get_task(OWNER, "t1")
    assert task is not None and task.status == "completed"
    assert store.list_file_changes(OWNER, "t1")[0].status == "applied"
    events, _total = store.list_events(OWNER, "t1", limit=500)
    failures = [e for e in events if e.event_type == "verification.failed"]
    assert len(failures) == 1
    payload = failures[0].payload()
    assert payload["recovery_options"] == ["fix_replan", "checkpoint_restore"]
    assert payload["checkpoint_id"] == store.list_checkpoints(OWNER, "t1")[0].id
    runs = store.list_test_runs(OWNER, "t1")
    assert any(r.status == "failed" for r in runs)


# ---------------------------------------------------------------------------
# Debugging Lab
# ---------------------------------------------------------------------------


def test_debug_not_reproduced_applies_nothing(tmp_path: Path) -> None:
    store = TaskStore(persistence.InMemoryBackend())
    _task(store, kind="debug", description="test_add fails with AssertionError")
    repo = _repo(tmp_path / "src", {"app.py": APP_PY, "tests/test_app.py": TEST_PY})
    plan = _plan(store, repo, _plan_json(COMMENT_DIFF, debug=True))
    # The planner stamped the reproduction role on the first run action.
    actions = plan.plan_data()["actions"]
    runs = [a for a in actions if a["tool"] == "run-test"]
    assert runs[0]["arguments"]["purpose"] == "reproduce"
    assert runs[1]["arguments"]["purpose"] == "regression"
    assert plan.plan_data()["debug"]["root_cause"] != ""
    _grant_pending(store)
    root = tmp_path / "wsroot"
    _execute(store, repo, root)
    # The error did not reproduce: no apply, no checkpoint, honest event.
    assert store.list_checkpoints(OWNER, "t1") == []
    assert store.get_workspace(OWNER, "t1") is None
    assert store.list_file_changes(OWNER, "t1")[0].status == "approved"
    assert "debug.not_reproduced" in _events(store)
    assert "debug.reproduced" not in _events(store)
    task = store.get_task(OWNER, "t1")
    assert task is not None and task.status == "completed"


def test_debug_reproduced_fix_applied_and_regression_passes(tmp_path: Path) -> None:
    store = TaskStore(persistence.InMemoryBackend())
    _task(store, kind="debug", description="test_add fails: add(1, 2) returns -1")
    repo = _repo(tmp_path / "src", {"app.py": BROKEN_APP_PY, "tests/test_app.py": TEST_PY})
    _plan(store, repo, _plan_json(FIX_DIFF, debug=True))
    _grant_pending(store)
    root = tmp_path / "wsroot"
    _execute(store, repo, root)
    assert "debug.reproduced" in _events(store)
    assert store.list_file_changes(OWNER, "t1")[0].status == "applied"
    assert _workspace_file(root, "app.py").read_text() == APP_PY
    runs = store.list_test_runs(OWNER, "t1")
    statuses = [r.status for r in runs]
    assert statuses[0] == "failed"  # reproduction on the broken code
    assert statuses[-1] == "passed"  # regression after the fix


# ---------------------------------------------------------------------------
# Project DNA
# ---------------------------------------------------------------------------


def test_dna_capture_provenance_and_planner_inclusion(tmp_path: Path) -> None:
    store = TaskStore(persistence.InMemoryBackend())
    _task(store)
    repo = _repo(
        tmp_path / "src",
        {"app.py": APP_PY, "tests/test_app.py": TEST_PY, "pyproject.toml": PYPROJECT},
    )
    record = dna_module.refresh_project_dna(
        store, owner_user_id=OWNER, project_id="p1", repo=repo
    )
    assert record is not None
    dna = json.loads(record.content)
    # Structured sections, each with provenance + confidence (Rev 2.0 §3).
    for section in ("architecture", "languages", "frameworks", "dependencies",
                    "conventions", "known_issues", "decisions"):
        assert section in dna, section
        assert dna[section]["source"] and dna[section]["confidence"] in (
            "fact", "derived", "inferred",
        )
    assert "python" in dna["languages"]["values"]
    assert "fastapi" in dna["frameworks"]["values"]
    assert "pytest" in dna["dependencies"]["values"]["python"]
    assert dna["conventions"]["values"]["has_tests"] is True
    # The planner receives the DNA as a delimited block.
    captured: list[str] = []
    _plan(store, repo, _plan_json(COMMENT_DIFF), captured)
    assert captured and "<<<PROJECT_DNA" in captured[0]
    assert "fastapi" in captured[0]
