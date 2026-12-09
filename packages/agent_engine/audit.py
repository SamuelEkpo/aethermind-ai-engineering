"""The audit-event writer (Technical Spec V3 §3.4/§7).

One function over the task store. Events are append-only; payloads
pass through the §9.3 redaction filter before they are persisted.
State transitions that must be atomic with their event use the
store's transactional accessors directly — this helper is for
single, standalone events (e.g. ``repository.reindexed``).
"""

from __future__ import annotations

from typing import Any

from apps.api.core.redaction import redact_value
from apps.api.core.task_store import AuditEventRecord, TaskStore


def record_event(
    store: TaskStore,
    *,
    owner_user_id: str,
    event_type: str,
    actor: str,
    project_id: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
    plan_id: str | None = None,
    approval_id: str | None = None,
    tool_execution_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> AuditEventRecord:
    return store.append_event(
        owner_user_id=owner_user_id,
        project_id=project_id,
        session_id=session_id,
        task_id=task_id,
        plan_id=plan_id,
        approval_id=approval_id,
        tool_execution_id=tool_execution_id,
        event_type=event_type,
        actor=actor,
        payload=redact_value(payload or {}),
    )


__all__ = ["record_event"]
