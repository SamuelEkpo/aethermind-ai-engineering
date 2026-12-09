"""Phase 1 store + executor enforcement — the §11.2 approval set.

These tests drive the store and the executor directly (no HTTP),
including direct executor invocation bypassing the API: enforcement
lives in the consumption transaction, so every path is checked.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from apps.api.core import persistence
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.task_store import (
    ConflictError,
    ExpiredError,
    TaskStore,
)
from packages.agent_engine import approvals as approval_engine
from packages.agent_engine import executor as executor_module
from packages.code_intelligence import RepoIndex

OWNER = "user-1"
NOW = "2026-12-09T00:00:00+00:00"


@pytest.fixture()
def store() -> TaskStore:
    return TaskStore(persistence.InMemoryBackend())


def _base(store: TaskStore) -> dict[str, str]:
    store.create_project(
        {
            "id": "proj-1", "owner_user_id": OWNER, "name": "P", "description": None,
            "default_runtime": "cloud", "status": "active", "created_at": NOW, "updated_at": NOW,
        }
    )
    store.create_session(
        {
            "id": "sess-1", "project_id": "proj-1", "owner_user_id": OWNER, "title": None,
            "status": "active", "created_at": NOW, "updated_at": NOW,
        }
    )
    store.create_link(
        {
            "id": "link-1", "project_id": "proj-1", "owner_user_id": OWNER,
            "customer_id": "cust-1", "repo_id": "repo-1", "provider": "public",
            "git_url": "https://example.com/r.git", "default_branch": None, "created_at": NOW,
        }
    )
    task = store.create_task(
        {
            "id": "task-1", "session_id": "sess-1", "project_id": "proj-1",
            "repository_id": "link-1", "owner_user_id": OWNER, "description": "do a thing",
            "status": "created", "current_plan_id": None, "failure_reason": None,
            "created_at": NOW, "updated_at": NOW,
        }
    )
    return {"task_id": task.id}


def _plan(store: TaskStore, *, with_push: bool = False) -> Any:
    """Persist a minimal plan (status planning) and return it."""
    task = store.get_task(OWNER, "task-1")
    assert task is not None
    store.transition_task(task, to_status="planning")
    actions = [
        {
            "action_id": "a1", "step_id": "s1", "tool": "run-test", "permission": "P2",
            "arguments": {"command": "pytest"}, "rationale": "verify",
        }
    ]
    if with_push:
        actions.append(
            {
                "action_id": "a2", "step_id": "s1", "tool": "push-pr", "permission": "P3",
                "arguments": {
                    "repo_id": "link-1", "branch": "aethermind/task-task-1",
                    "change_ids": [], "title": "Change",
                },
                "rationale": "ship it",
            }
        )
    plan_id = str(uuid.uuid4())
    plan_data = {
        "summary": "plan",
        "steps": [{"id": "s1", "title": "Step", "detail": ""}],
        "actions": actions,
        "inspection": {},
    }
    return store.persist_plan_bundle(
        task=store.get_task(OWNER, "task-1"),  # type: ignore[arg-type]
        plan_values={
            "id": plan_id, "task_id": "task-1", "owner_user_id": OWNER, "version": 1,
            "status": "draft", "plan_json": json.dumps(plan_data),
            "action_set_hash": approval_engine.action_set_hash(actions),
            "model_provider": None, "model_id": "double", "supersedes_plan_id": None,
            "created_at": NOW,
        },
        execution_values=[],
        file_change_values=[],
    )


def _repo(tmp_path: Path) -> IngestedRepo:
    (tmp_path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_app.py").write_text(
        "from app import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8"
    )
    index = RepoIndex.build(tmp_path)
    return IngestedRepo(
        repo_id="repo-1", git_url="https://example.com/r.git", root=tmp_path,
        size_bytes=64, index=index, source="public",
    )


def _execute(store: TaskStore, repo: IngestedRepo, push_fn: Any = None) -> Any:
    task = store.get_task(OWNER, "task-1")
    assert task is not None
    return asyncio.run(
        executor_module.execute_task(
            store, task=task, repo=repo, provider=None, push_fn=push_fn
        )
    )


def test_execute_with_no_approval_at_all(store: TaskStore, tmp_path: Path) -> None:
    _base(store)
    _plan(store)
    # The task sits in awaiting_approval (as the API leaves it) but no
    # approval row exists at all: consumption must refuse.
    store._update("tasks", {"id": "task-1"}, {"status": "awaiting_approval"})
    with pytest.raises(ConflictError) as exc:
        _execute(store, _repo(tmp_path))
    assert exc.value.code == "approval_missing"
    assert store.list_test_runs(OWNER, "task-1") == []


def test_execute_with_pending_approval(store: TaskStore, tmp_path: Path) -> None:
    _base(store)
    plan = _plan(store)
    task = store.get_task(OWNER, "task-1")
    approval_engine.request_approval(store, task=task, plan=plan)  # type: ignore[arg-type]
    with pytest.raises(ConflictError) as exc:
        _execute(store, _repo(tmp_path))
    assert exc.value.code == "approval_missing"


def test_double_execute_on_one_grant(store: TaskStore, tmp_path: Path) -> None:
    _base(store)
    plan = _plan(store)
    task = store.get_task(OWNER, "task-1")
    approval = approval_engine.request_approval(store, task=task, plan=plan)  # type: ignore[arg-type]
    task = store.get_task(OWNER, "task-1")
    approval_engine.grant(store, task=task, approval=approval, decided_by=OWNER, note=None)  # type: ignore[arg-type]
    summary = _execute(store, _repo(tmp_path))
    assert summary["plan_version"] == 1
    runs_after_first = len(store.list_test_runs(OWNER, "task-1"))
    assert runs_after_first == 1
    with pytest.raises(ConflictError) as exc:
        _execute(store, _repo(tmp_path))
    assert exc.value.code in ("approval_consumed", "task_not_approved")
    assert len(store.list_test_runs(OWNER, "task-1")) == runs_after_first


def test_grant_after_expiry_is_410_and_execute_blocked(store: TaskStore, tmp_path: Path) -> None:
    _base(store)
    plan = _plan(store)
    task = store.get_task(OWNER, "task-1")
    approval = approval_engine.request_approval(store, task=task, plan=plan)  # type: ignore[arg-type]
    store._update("approvals", {"id": approval.id}, {"expires_at": "2020-01-01T00:00:00+00:00"})
    task = store.get_task(OWNER, "task-1")
    approval = store.get_approval(OWNER, approval.id)  # re-read with the lapsed expiry
    assert approval is not None
    with pytest.raises(ExpiredError):
        approval_engine.grant(store, task=task, approval=approval, decided_by=OWNER, note=None)  # type: ignore[arg-type]
    with pytest.raises(ConflictError):
        _execute(store, _repo(tmp_path))


def test_tampered_action_set_hash_mismatch(store: TaskStore, tmp_path: Path) -> None:
    _base(store)
    plan = _plan(store)
    task = store.get_task(OWNER, "task-1")
    approval = approval_engine.request_approval(store, task=task, plan=plan)  # type: ignore[arg-type]
    task = store.get_task(OWNER, "task-1")
    approval_engine.grant(store, task=task, approval=approval, decided_by=OWNER, note=None)  # type: ignore[arg-type]
    # Material change after grant: the plan's action set no longer
    # matches the hash the approval was bound to.
    store._update("plans", {"id": plan.id}, {"action_set_hash": "0" * 64})
    with pytest.raises(ConflictError) as exc:
        _execute(store, _repo(tmp_path))
    assert exc.value.code == "plan_hash_mismatch"
    refreshed = store.get_approval(OWNER, approval.id)
    assert refreshed is not None and refreshed.status == "invalidated"


def test_granted_for_v1_after_supersede_by_v2(store: TaskStore, tmp_path: Path) -> None:
    _base(store)
    plan_v1 = _plan(store)
    task = store.get_task(OWNER, "task-1")
    approval = approval_engine.request_approval(store, task=task, plan=plan_v1)  # type: ignore[arg-type]
    task = store.get_task(OWNER, "task-1")
    approval_engine.grant(store, task=task, approval=approval, decided_by=OWNER, note=None)  # type: ignore[arg-type]
    # A re-plan supersedes v1: its granted approval is invalidated.
    task = store.get_task(OWNER, "task-1")
    store.supersede_plan(task=task, plan=plan_v1)  # type: ignore[arg-type]
    refreshed = store.get_approval(OWNER, approval.id)
    assert refreshed is not None and refreshed.status == "invalidated"
    with pytest.raises(ConflictError):
        _execute(store, _repo(tmp_path))


def test_push_pr_cannot_execute_without_p3_grant(store: TaskStore, tmp_path: Path) -> None:
    _base(store)
    plan = _plan(store, with_push=True)
    task = store.get_task(OWNER, "task-1")
    approval_engine.request_approval(store, task=task, plan=plan)  # type: ignore[arg-type]  # pending only
    calls: list[Any] = []

    async def push_fn(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"status": "created", "pr_url": "https://example.com/pr/1"}

    with pytest.raises(ConflictError) as exc:
        _execute(store, _repo(tmp_path), push_fn=push_fn)
    assert exc.value.code == "approval_missing"
    assert calls == []


def test_cancellation_invalidates_granted_approval(store: TaskStore) -> None:
    _base(store)
    plan = _plan(store)
    task = store.get_task(OWNER, "task-1")
    approval = approval_engine.request_approval(store, task=task, plan=plan)  # type: ignore[arg-type]
    task = store.get_task(OWNER, "task-1")
    approval_engine.grant(store, task=task, approval=approval, decided_by=OWNER, note=None)  # type: ignore[arg-type]
    task = store.get_task(OWNER, "task-1")
    store.cancel_task(task)  # type: ignore[arg-type]
    refreshed = store.get_approval(OWNER, approval.id)
    assert refreshed is not None and refreshed.status == "invalidated"
    cancelled = store.get_task(OWNER, "task-1")
    assert cancelled is not None and cancelled.status == "cancelled"


def test_audit_events_are_append_only(store: TaskStore) -> None:
    surface = store.audit_accessor_surface()
    assert "append_event" in surface and "list_events" in surface
    for name in surface:
        assert not name.startswith(("update", "delete", "remove", "edit"))


def test_fail_stale_tasks(store: TaskStore) -> None:
    _base(store)
    task = store.get_task(OWNER, "task-1")
    store.transition_task(task, to_status="inspecting")  # type: ignore[arg-type]
    store._update("tasks", {"id": "task-1"}, {"updated_at": "2020-01-01T00:00:00+00:00"})
    count = store.fail_stale_tasks(stale_before_iso="2021-01-01T00:00:00+00:00")
    assert count == 1
    failed = store.get_task(OWNER, "task-1")
    assert failed is not None
    assert failed.status == "failed" and failed.failure_reason == "interrupted_by_restart"


def test_failure_reason_cleared_when_task_recovers(store: TaskStore) -> None:
    _base(store)
    task = store.get_task(OWNER, "task-1")
    store.transition_task(task, to_status="planning")  # type: ignore[arg-type]
    current = store.get_task(OWNER, "task-1")
    store.transition_task(current, to_status="failed", failure_reason="planner_error")  # type: ignore[arg-type]
    failed = store.get_task(OWNER, "task-1")
    assert failed is not None and failed.failure_reason == "planner_error"
    store.transition_task(failed, to_status="inspecting")
    recovered = store.get_task(OWNER, "task-1")
    assert recovered is not None
    assert recovered.status == "inspecting" and recovered.failure_reason is None


def test_illegal_transition_rejected(store: TaskStore) -> None:
    _base(store)
    task = store.get_task(OWNER, "task-1")
    store.transition_task(task, to_status="planning")  # type: ignore[arg-type]
    stale = store.get_task(OWNER, "task-1")
    # Replaying a transition from a stale snapshot must fail, not corrupt.
    with pytest.raises(ConflictError):
        store.transition_task(task, to_status="planning")  # type: ignore[arg-type]
    assert stale is not None
