"""The approval engine (Technical Spec V3 §8.2).

Approvals are **action-bound**: a grant covers exactly one plan
version and one action set, identified by a SHA-256 over the
canonical JSON of the ordered ``[{action_id, tool, arguments}]``
list. Grants expire after ``APPROVAL_TTL_MINUTES`` and never extend;
a grant is consumed exactly once, by the executor, in the §8.3
consumption transaction (implemented in the task store so the state
changes and audit events commit together).

This module owns the hash, issuance and the decision operations;
enforcement lives in the executor and the broker, never here alone.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from apps.api.core.task_store import (
    ApprovalRecord,
    PlanRecord,
    TaskRecord,
    TaskStore,
)

# The single named TTL constant (§8.2). Changing the approval window
# means changing this one value.
APPROVAL_TTL_MINUTES = 30


def action_set_hash(actions: list[dict[str, Any]]) -> str:
    """SHA-256 over canonical JSON of the ordered action set."""
    canonical = [
        {
            "action_id": action["action_id"],
            "tool": action["tool"],
            "arguments": action.get("arguments", {}),
        }
        for action in actions
    ]
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def request_approval(
    store: TaskStore, *, task: TaskRecord, plan: PlanRecord
) -> ApprovalRecord:
    """Issue the pending approval for a freshly persisted plan."""
    expires_at = (datetime.now(UTC) + timedelta(minutes=APPROVAL_TTL_MINUTES)).strftime(
        "%Y-%m-%dT%H:%M:%S+00:00"
    )
    return store.issue_approval(task=task, plan=plan, expires_at=expires_at)


def _decide(
    store: TaskStore,
    *,
    task: TaskRecord,
    approval: ApprovalRecord,
    decision: str,
    decided_by: str,
    note: str | None,
) -> ApprovalRecord:
    plan = store.get_plan(task.owner_user_id, approval.plan_id)
    if plan is None:
        from apps.api.core.task_store import NotFoundError

        raise NotFoundError("plan_not_found", "The approval's plan no longer exists.")
    return store.decide_approval(
        task=task,
        plan=plan,
        approval=approval,
        decision=decision,
        decided_by_user_id=decided_by,
        note=note,
    )


def grant(
    store: TaskStore,
    *,
    task: TaskRecord,
    approval: ApprovalRecord,
    decided_by: str,
    note: str | None,
) -> ApprovalRecord:
    return _decide(
        store, task=task, approval=approval, decision="grant", decided_by=decided_by, note=note
    )


def reject(
    store: TaskStore,
    *,
    task: TaskRecord,
    approval: ApprovalRecord,
    decided_by: str,
    note: str | None,
) -> ApprovalRecord:
    return _decide(
        store, task=task, approval=approval, decision="reject", decided_by=decided_by, note=note
    )


__all__ = [
    "APPROVAL_TTL_MINUTES",
    "action_set_hash",
    "grant",
    "reject",
    "request_approval",
]
