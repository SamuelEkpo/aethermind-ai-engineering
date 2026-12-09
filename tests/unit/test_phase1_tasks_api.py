"""Phase 1 task lifecycle API — the §10 acceptance script, automated.

Runs the full flow against a fake model (a test double returning a
canned plan) and a fake clone: create project → ingest-and-link →
session + task → plan persisted → execute-without-approval blocked →
reject path → expiry path → grant → execute → results + audit trail.
No real model is used here (free-tier ceiling, Spec V3 D5); the
planner, approval engine, executor and broker are all real.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from apps.api.core import customer_repos
from apps.api.core.config import settings
from apps.api.main import create_app
from apps.api.routes import tasks as tasks_routes
from fastapi.testclient import TestClient

APP_PY = "def add(a, b):\n    return a + b\n"
TEST_PY = "from app import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
VALID_DIFF = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a + b
+    return a + b  # addition
"""

PLAN_JSON = json.dumps(
    {
        "summary": "Annotate add() and verify with the test suite.",
        "steps": [
            {"id": "s1", "title": "Patch app.py", "detail": "Add a clarifying comment."},
            {"id": "s2", "title": "Run tests", "detail": "Run pytest in the sandbox."},
        ],
        "actions": [
            {
                "action_id": "x1",
                "step_id": "s2",
                "tool": "run-test",
                "arguments": {"command": "pytest"},
                "rationale": "Verify the change.",
            }
        ],
        "patches": [{"path": "app.py", "diff": VALID_DIFF, "summary": "Comment on add()."}],
    }
)

PASSWORD = "correct horse battery"


def _fake_clone(url: str, dest: Path, _timeout: int) -> None:
    dest.mkdir(parents=True)
    (dest / "app.py").write_text(APP_PY, encoding="utf-8")
    tests = dest / "tests"
    tests.mkdir()
    (tests / "test_app.py").write_text(TEST_PY, encoding="utf-8")


def _public_resolver(_host: str) -> list[str]:
    return ["93.184.216.34"]


@pytest.fixture()
def api_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    # Enable the API-key middleware (as in production) so user-minted
    # keys resolve to a user identity on request.state.
    from apps.api.core.security import hash_api_key

    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_key_for_tests"))
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    monkeypatch.setattr(tasks_routes, "_model_complete", lambda _app, _prompt: PLAN_JSON)

    def sync_schedule(request: Any, *, store: Any, task: Any, repo: Any) -> None:
        # Run the planning job to completion on its own thread/loop —
        # the route itself is async, so asyncio.run cannot nest here.
        import threading

        def _run() -> None:
            asyncio.run(
                tasks_routes._run_planning_job(
                    store=store,
                    task=task,
                    repo=repo,
                    app=request.app,
                    usage_store=tasks_routes.quota.get_store(request),
                    customer_id=customer_repos.customer_id_for_request(request),
                )
            )

        thread = threading.Thread(target=_run)
        thread.start()
        thread.join(timeout=60)

    monkeypatch.setattr(tasks_routes, "_schedule_planning", sync_schedule)
    return TestClient(create_app())


def _user_key(client: TestClient, email: str) -> tuple[str, str]:
    """Register a user; return (JWT, user API key)."""
    body = client.post(
        "/v1/auth/register", json={"email": email, "password": PASSWORD}
    ).json()
    token = body["access_token"]
    key = client.post(
        "/v1/auth/keys",
        json={"label": "phase1"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["api_key"]
    return token, key


def _h(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


def _setup_task(client: TestClient, key: str) -> dict[str, Any]:
    """Project + ingest-link + session + task; returns the task view."""
    project = client.post("/v1/projects", json={"name": "Alpha"}, headers=_h(key))
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    link = client.post(
        f"/v1/projects/{project_id}/repositories/ingest",
        json={"git_url": "https://github.com/acme/alpha.git"},
        headers=_h(key),
    )
    assert link.status_code == 201, link.text
    assert link.json()["files_indexed"] == 2
    session = client.post(
        "/v1/sessions", json={"project_id": project_id}, headers=_h(key)
    )
    assert session.status_code == 201, session.text
    task = client.post(
        "/v1/tasks",
        json={
            "session_id": session.json()["id"],
            "repository_id": link.json()["id"],
            "description": "Annotate the add function and run the tests",
        },
        headers=_h(key),
    )
    assert task.status_code == 202, task.text
    return task.json()


def test_acceptance_happy_path(api_client: TestClient) -> None:
    """§10 steps 1–3, 5, 8–10: plan, grant, execute, results, events."""
    _token, key = _user_key(api_client, "ada@example.com")
    task = _setup_task(api_client, key)
    task_id = task["id"]

    # Planning ran synchronously via the test schedule: the task awaits approval.
    current = api_client.get(f"/v1/tasks/{task_id}", headers=_h(key)).json()
    assert current["status"] == "awaiting_approval"

    plan = api_client.get(f"/v1/tasks/{task_id}/plan", headers=_h(key)).json()
    assert plan["version"] == 1
    tools = {a["tool"] for a in plan["actions"]}
    assert {"inspect-repo", "generate-plan", "propose-patch", "run-test"} <= tools
    run_test = next(a for a in plan["actions"] if a["tool"] == "run-test")
    assert run_test["permission"] == "P2"
    assert run_test["arguments"]["command"] == "pytest"
    assert plan["inspection"]["file_count"] == 2

    changes = api_client.get(f"/v1/tasks/{task_id}/changes", headers=_h(key)).json()["data"]
    assert len(changes) == 1 and changes[0]["status"] == "proposed"
    assert changes[0]["diff"] == VALID_DIFF

    # Step 4 (negative): execute with only a PENDING approval must fail.
    blocked = api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key))
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "approval_missing"
    results = api_client.get(f"/v1/tasks/{task_id}/results", headers=_h(key)).json()
    assert results["test_runs"] == []
    assert [e for e in results["executions"] if e["permission"] in ("P2", "P3")] == []

    approvals = api_client.get(f"/v1/tasks/{task_id}/approvals", headers=_h(key)).json()["data"]
    assert len(approvals) == 1 and approvals[0]["status"] == "pending"
    approval_id = approvals[0]["id"]

    # Step 8: grant, execute, approval consumed; second execute re-runs nothing.
    granted = api_client.post(
        f"/v1/approvals/{approval_id}/grant", json={"note": "looks good"}, headers=_h(key)
    )
    assert granted.status_code == 200, granted.text
    assert granted.json()["status"] == "granted"

    executed = api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key))
    assert executed.status_code == 200, executed.text
    assert executed.json()["task"]["status"] == "completed"

    again = api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key))
    assert again.status_code == 409
    assert again.json()["code"] == "task_not_approved"

    # Step 9: results — approval relied upon, outcomes, changes NOT applied.
    results = api_client.get(f"/v1/tasks/{task_id}/results", headers=_h(key)).json()
    assert results["approval"]["status"] == "consumed"
    assert results["changes"][0]["status"] == "approved"  # never "applied" in Phase 1
    assert len(results["test_runs"]) == 1
    run = results["test_runs"][0]
    assert run["command"] == "pytest"
    assert run["status"] in ("passed", "failed", "error", "skipped")
    if run["status"] == "passed":
        assert run["exit_code"] == 0
    assert run["sandbox_provider"] is not None

    # Step 10: the audit trail contains every transition, in order.
    events = api_client.get(f"/v1/tasks/{task_id}/events", headers=_h(key)).json()["data"]
    types = [e["event_type"] for e in events]
    assert types[0] == "task.created"
    for expected in (
        "repository.inspected",
        "plan.generated",
        "approval.required",
        "approval.granted",
        "approval.consumed",
        "execution.started",
        "test.started",
        "test.completed",
        "task.completed",
    ):
        assert expected in types, types
    assert types.index("approval.granted") < types.index("approval.consumed")
    seqs = [e["seq"] for e in events]
    assert seqs == sorted(seqs)


def test_rejection_path(api_client: TestClient) -> None:
    """§10 step 6: rejection is persisted and execution stays impossible."""
    _token, key = _user_key(api_client, "rej@example.com")
    task = _setup_task(api_client, key)
    task_id = task["id"]
    approval = api_client.get(f"/v1/tasks/{task_id}/approvals", headers=_h(key)).json()["data"][0]
    rejected = api_client.post(
        f"/v1/approvals/{approval['id']}/reject",
        json={"note": "not now"},
        headers=_h(key),
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    current = api_client.get(f"/v1/tasks/{task_id}", headers=_h(key)).json()
    assert current["status"] == "rejected"
    blocked = api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key))
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "task_not_approved"
    events = api_client.get(f"/v1/tasks/{task_id}/events", headers=_h(key)).json()["data"]
    assert "approval.rejected" in [e["event_type"] for e in events]


def test_expiry_and_reissuance(api_client: TestClient) -> None:
    """§10 step 7: late grant is 410; a fresh approval for the same
    plan version can be issued and granted."""
    _token, key = _user_key(api_client, "exp@example.com")
    task = _setup_task(api_client, key)
    task_id = task["id"]
    approval = api_client.get(f"/v1/tasks/{task_id}/approvals", headers=_h(key)).json()["data"][0]

    from types import SimpleNamespace

    store = tasks_routes.tc.get_task_store(SimpleNamespace(app=api_client.app))
    store._update("approvals", {"id": approval["id"]}, {"expires_at": "2020-01-01T00:00:00+00:00"})

    late = api_client.post(f"/v1/approvals/{approval['id']}/grant", json={}, headers=_h(key))
    assert late.status_code == 410, late.text
    assert late.json()["code"] == "approval_expired"
    current = api_client.get(f"/v1/tasks/{task_id}", headers=_h(key)).json()
    assert current["status"] == "expired"

    replan = api_client.post(f"/v1/tasks/{task_id}/replan", headers=_h(key))
    assert replan.status_code == 202, replan.text
    assert replan.json()["status"] == "awaiting_approval"
    approvals = api_client.get(f"/v1/tasks/{task_id}/approvals", headers=_h(key)).json()["data"]
    pending = [a for a in approvals if a["status"] == "pending"]
    assert len(pending) == 1
    plan = api_client.get(f"/v1/tasks/{task_id}/plan", headers=_h(key)).json()
    assert plan["version"] == 1  # same plan version, fresh approval
    granted = api_client.post(f"/v1/approvals/{pending[0]['id']}/grant", json={}, headers=_h(key))
    assert granted.status_code == 200


def test_cross_tenant_isolation(api_client: TestClient) -> None:
    """§11.1: another user's task/plan/approval are 404, never 403."""
    _t1, key_a = _user_key(api_client, "owner@example.com")
    _t2, key_b = _user_key(api_client, "other@example.com")
    task = _setup_task(api_client, key_a)
    task_id = task["id"]
    approval = api_client.get(f"/v1/tasks/{task_id}/approvals", headers=_h(key_a)).json()["data"][0]
    for method, path in (
        ("GET", f"/v1/tasks/{task_id}"),
        ("GET", f"/v1/tasks/{task_id}/plan"),
        ("GET", f"/v1/tasks/{task_id}/events"),
        ("GET", f"/v1/approvals/{approval['id']}"),
        ("POST", f"/v1/approvals/{approval['id']}/grant"),
        ("POST", f"/v1/tasks/{task_id}/execute"),
        ("POST", f"/v1/tasks/{task_id}/cancel"),
    ):
        response = api_client.request(method, path, headers=_h(key_b), json={})
        assert response.status_code == 404, (method, path, response.text)


def test_idempotency(api_client: TestClient) -> None:
    _token, key = _user_key(api_client, "idem@example.com")
    headers = {**_h(key), "Idempotency-Key": "proj-1"}
    first = api_client.post("/v1/projects", json={"name": "Once"}, headers=headers)
    second = api_client.post("/v1/projects", json={"name": "Once"}, headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    conflict = api_client.post("/v1/projects", json={"name": "Different"}, headers=headers)
    assert conflict.status_code == 422
    assert conflict.json()["code"] == "idempotency_key_reused"
    listing = api_client.get("/v1/projects", headers=_h(key)).json()
    assert listing["total"] == 1


def test_unauthenticated_rejected(api_client: TestClient) -> None:
    # No key at all: the platform middleware rejects with 401.
    assert api_client.get("/v1/projects").status_code == 401
    # An environment key resolves to a customer bucket, never a user:
    # the task surface refuses it with the §6.1 envelope.
    response = api_client.get("/v1/projects", headers=_h("am_env_key_for_tests"))
    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


def test_contract_surface(api_client: TestClient) -> None:
    """The §6 endpoints exist with the specified methods."""
    spec = api_client.app.openapi()
    expected = {
        ("/v1/projects", "post"), ("/v1/projects", "get"),
        ("/v1/projects/{project_id}", "get"), ("/v1/projects/{project_id}", "patch"),
        ("/v1/projects/{project_id}/repositories", "post"),
        ("/v1/projects/{project_id}/repositories", "get"),
        ("/v1/projects/{project_id}/repositories/{link_id}", "delete"),
        ("/v1/projects/{project_id}/repositories/{link_id}/reindex", "post"),
        ("/v1/sessions", "post"), ("/v1/sessions/{session_id}", "get"),
        ("/v1/projects/{project_id}/sessions", "get"),
        ("/v1/sessions/{session_id}/close", "post"),
        ("/v1/tasks", "post"), ("/v1/tasks", "get"), ("/v1/tasks/{task_id}", "get"),
        ("/v1/tasks/{task_id}/plan", "get"), ("/v1/tasks/{task_id}/replan", "post"),
        ("/v1/tasks/{task_id}/approvals", "get"), ("/v1/approvals/{approval_id}", "get"),
        ("/v1/approvals/{approval_id}/grant", "post"),
        ("/v1/approvals/{approval_id}/reject", "post"),
        ("/v1/tasks/{task_id}/changes", "get"), ("/v1/tasks/{task_id}/results", "get"),
        ("/v1/tasks/{task_id}/events", "get"), ("/v1/tasks/{task_id}/execute", "post"),
        ("/v1/tasks/{task_id}/cancel", "post"),
    }
    actual = {
        (path, method)
        for path, ops in spec["paths"].items()
        for method in ops
        if method in ("get", "post", "patch", "delete", "put")
    }
    missing = expected - actual
    assert not missing, missing
