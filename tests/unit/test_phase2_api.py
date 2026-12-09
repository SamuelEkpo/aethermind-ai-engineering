"""Phase 2 task API — apply/checkpoint/restore, Project DNA and the
recovery flows, end to end through the HTTP surface.

The model is a test double (prompt-sensitive canned plans) and the
sandbox is a deterministic provider double injected in place of
``provider_from_settings``: its test command fails iff the tree it is
handed still contains the broken implementation. Everything else —
planner, approval engine, executor, workspace, checkpoints, DNA —
is the real code.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from apps.api.core import customer_repos
from apps.api.core.config import settings
from apps.api.core.sandbox import BuildOutcome, SandboxProvider
from apps.api.main import create_app
from apps.api.routes import tasks as tasks_routes
from fastapi.testclient import TestClient

APP_PY = "def add(a, b):\n    return a + b\n"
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


def _plan(diff: str) -> str:
    return json.dumps(
        {
            "summary": "Apply a change to add() and run the tests.",
            "steps": [{"id": "s1", "title": "Change + verify", "detail": ""}],
            "actions": [
                {"action_id": "x1", "step_id": "s1", "tool": "apply-patch",
                 "arguments": {}, "rationale": "Apply to the workspace."},
                {"action_id": "x2", "step_id": "s1", "tool": "run-test",
                 "arguments": {"command": "pytest"}, "rationale": "Verify."},
            ],
            "patches": [{"path": "app.py", "diff": diff, "summary": "edit add()"}],
        }
    )


APPLY_PLAN = _plan(COMMENT_DIFF)
BREAKING_PLAN = _plan(BREAKING_DIFF)

PASSWORD = "phase2" "-test-" "password"


class ContentStubProvider(SandboxProvider):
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


def _fake_clone(url: str, dest: Path, _timeout: int) -> None:
    dest.mkdir(parents=True)
    (dest / "app.py").write_text(APP_PY, encoding="utf-8")
    (dest / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    tests = dest / "tests"
    tests.mkdir()
    (tests / "test_app.py").write_text(TEST_PY, encoding="utf-8")


def _public_resolver(_host: str) -> list[str]:
    return ["93.184.216.34"]


def _model_complete(_app: Any, prompt: str) -> str:
    """Prompt-sensitive double: a task asking to 'break' add gets the
    breaking plan; a fix re-plan (failure evidence in the prompt) and
    everything else get the harmless comment plan."""
    if "PREVIOUS VERIFICATION FAILURE" in prompt:
        return APPLY_PLAN
    if "break add" in prompt.lower():
        return BREAKING_PLAN
    return APPLY_PLAN


@pytest.fixture()
def api_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    from apps.api.core.security import hash_api_key

    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_key_for_tests"))
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(customer_repos, "clone_repo", _fake_clone)
    monkeypatch.setattr(customer_repos, "_default_resolver", _public_resolver)
    monkeypatch.setattr(tasks_routes, "_model_complete", _model_complete)
    monkeypatch.setattr(
        tasks_routes, "provider_from_settings", lambda _s: ContentStubProvider()
    )

    def sync_schedule(request: Any, *, store: Any, task: Any, repo: Any,
                      failure_block: Any = None) -> None:
        import threading

        def _run() -> None:
            asyncio.run(
                tasks_routes._run_planning_job(
                    store=store, task=task, repo=repo, app=request.app,
                    usage_store=tasks_routes.quota.get_store(request),
                    customer_id=customer_repos.customer_id_for_request(request),
                    failure_block=failure_block,
                )
            )

        thread = threading.Thread(target=_run)
        thread.start()
        thread.join(timeout=60)

    monkeypatch.setattr(tasks_routes, "_schedule_planning", sync_schedule)
    return TestClient(create_app())


def _user_key(client: TestClient, email: str) -> tuple[str, str]:
    body = client.post(
        "/v1/auth/register", json={"email": email, "password": PASSWORD}
    ).json()
    token = body["access_token"]
    key = client.post(
        "/v1/auth/keys", json={"label": "phase2"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["api_key"]
    return token, key


def _h(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


def _setup_task(client: TestClient, key: str, description: str) -> dict[str, Any]:
    project = client.post("/v1/projects", json={"name": "Alpha"}, headers=_h(key))
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    link = client.post(
        f"/v1/projects/{project_id}/repositories/ingest",
        json={"git_url": "https://github.com/acme/alpha.git"},
        headers=_h(key),
    )
    assert link.status_code == 201, link.text
    session = client.post("/v1/sessions", json={"project_id": project_id}, headers=_h(key))
    assert session.status_code == 201, session.text
    task = client.post(
        "/v1/tasks",
        json={
            "session_id": session.json()["id"],
            "repository_id": link.json()["id"],
            "description": description,
        },
        headers=_h(key),
    )
    assert task.status_code == 202, task.text
    view = task.json()
    view["_project_id"] = project_id
    return view


def _grant_pending(client: TestClient, key: str, task_id: str) -> None:
    approvals = client.get(f"/v1/tasks/{task_id}/approvals", headers=_h(key)).json()["data"]
    pending = [a for a in approvals if a["status"] == "pending"]
    assert pending, approvals
    granted = client.post(
        f"/v1/approvals/{pending[0]['id']}/grant", json={}, headers=_h(key)
    )
    assert granted.status_code == 200, granted.text


def _workspace_app_py(client_root: Path, task_id: str) -> Path:
    matches = list((client_root / "ws").glob(f"task_workspaces/*/{task_id}/app.py"))
    assert len(matches) == 1, matches
    return matches[0]


def test_apply_checkpoint_restore_flow(api_client: TestClient, tmp_path: Path) -> None:
    _token, key = _user_key(api_client, "grace@example.com")
    task = _setup_task(api_client, key, "Annotate add and run tests")
    task_id = task["id"]

    plan = api_client.get(f"/v1/tasks/{task_id}/plan", headers=_h(key)).json()
    tools = {a["tool"] for a in plan["actions"]}
    assert "apply-patch" in tools
    apply_action = next(a for a in plan["actions"] if a["tool"] == "apply-patch")
    assert apply_action["permission"] == "P2"
    assert len(apply_action["arguments"]["change_ids"]) == 1

    # No grant yet: execution is refused and nothing is applied.
    blocked = api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key))
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "approval_missing"

    _grant_pending(api_client, key, task_id)
    executed = api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key))
    assert executed.status_code == 200, executed.text
    assert executed.json()["task"]["status"] == "completed"

    results = api_client.get(f"/v1/tasks/{task_id}/results", headers=_h(key)).json()
    change = results["changes"][0]
    assert change["status"] == "applied"
    assert change["applied_diff"] and "# addition" in change["applied_diff"]
    assert results["workspace"]["status"] == "applied"
    assert len(results["checkpoints"]) == 1
    checkpoint = results["checkpoints"][0]
    assert checkpoint["status"] == "active"
    assert {f["path"] for f in checkpoint["files"]} >= {"app.py", "pyproject.toml"}
    assert _workspace_app_py(tmp_path, task_id).read_text().endswith("# addition\n")

    events = api_client.get(f"/v1/tasks/{task_id}/events", headers=_h(key)).json()["data"]
    types = [e["event_type"] for e in events]
    assert types.index("checkpoint.created") < types.index("file.applied")

    # Restore: request authors a plan + approval; it does NOT run yet.
    requested = api_client.post(
        f"/v1/tasks/{task_id}/checkpoints/{checkpoint['id']}/restore-request",
        headers=_h(key),
    )
    assert requested.status_code == 202, requested.text
    assert requested.json()["approval"]["status"] == "pending"
    current = api_client.get(f"/v1/tasks/{task_id}", headers=_h(key)).json()
    assert current["status"] == "awaiting_approval"
    assert _workspace_app_py(tmp_path, task_id).read_text().endswith("# addition\n")

    blocked_restore = api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key))
    assert blocked_restore.status_code == 409
    assert blocked_restore.json()["code"] == "approval_missing"

    _grant_pending(api_client, key, task_id)
    restored = api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key))
    assert restored.status_code == 200, restored.text
    assert _workspace_app_py(tmp_path, task_id).read_text() == APP_PY
    results = api_client.get(f"/v1/tasks/{task_id}/results", headers=_h(key)).json()
    assert results["checkpoints"][0]["status"] == "restored"
    assert results["workspace"]["status"] == "restored"
    events = api_client.get(f"/v1/tasks/{task_id}/events", headers=_h(key)).json()["data"]
    assert "checkpoint.restored" in [e["event_type"] for e in events]

    # A second restore of the same checkpoint is refused.
    again = api_client.post(
        f"/v1/tasks/{task_id}/checkpoints/{checkpoint['id']}/restore-request",
        headers=_h(key),
    )
    assert again.status_code == 409
    assert again.json()["code"] == "checkpoint_not_active"


def test_project_dna_endpoint(api_client: TestClient) -> None:
    _token, key = _user_key(api_client, "dna@example.com")
    task = _setup_task(api_client, key, "Annotate add and run tests")
    project_id = task["_project_id"]
    dna = api_client.get(f"/v1/projects/{project_id}/dna", headers=_h(key))
    assert dna.status_code == 200, dna.text
    content = dna.json()["content"]
    assert "python" in content["languages"]["values"]
    assert "fastapi" in content["frameworks"]["values"]
    assert content["frameworks"]["source"] == "dependency manifests"
    assert content["frameworks"]["confidence"] == "fact"
    assert content["conventions"]["values"]["has_tests"] is True

    # Another owner cannot see the project or its DNA.
    _token2, key2 = _user_key(api_client, "mallory@example.com")
    assert api_client.get(f"/v1/projects/{project_id}/dna", headers=_h(key2)).status_code == 404
    checkpoints = api_client.get(
        f"/v1/tasks/{task['id']}/checkpoints", headers=_h(key2)
    )
    assert checkpoints.status_code == 404


def test_recovery_fix_replan_is_bounded(api_client: TestClient, tmp_path: Path) -> None:
    _token, key = _user_key(api_client, "fix@example.com")
    task = _setup_task(api_client, key, "Break add and run the tests")
    task_id = task["id"]
    _grant_pending(api_client, key, task_id)
    executed = api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key))
    assert executed.status_code == 200, executed.text

    results = api_client.get(f"/v1/tasks/{task_id}/results", headers=_h(key)).json()
    assert results["changes"][0]["status"] == "applied"
    recovery = results["recovery"]
    assert recovery is not None
    assert recovery["taken"] is None
    assert recovery["fix_replan_available"] is True
    assert recovery["checkpoint_id"] == results["checkpoints"][0]["id"]

    # The one permitted fix proposal: planned with the failure evidence.
    replanned = api_client.post(f"/v1/tasks/{task_id}/replan", headers=_h(key))
    assert replanned.status_code == 202, replanned.text
    current = api_client.get(f"/v1/tasks/{task_id}", headers=_h(key)).json()
    assert current["status"] == "awaiting_approval"
    results = api_client.get(f"/v1/tasks/{task_id}/results", headers=_h(key)).json()
    assert results["recovery"]["fix_replan_available"] is False

    # Grant + execute the fix: it applies cleanly and verifies green.
    _grant_pending(api_client, key, task_id)
    fixed = api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key))
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["task"]["status"] == "completed"
    runs = api_client.get(f"/v1/tasks/{task_id}/results", headers=_h(key)).json()["test_runs"]
    assert runs[-1]["status"] == "passed"

    # No second fix proposal for the same failure.
    again = api_client.post(f"/v1/tasks/{task_id}/replan", headers=_h(key))
    assert again.status_code == 409


def test_recovery_restore_records_path_taken(api_client: TestClient, tmp_path: Path) -> None:
    _token, key = _user_key(api_client, "rollback@example.com")
    task = _setup_task(api_client, key, "Break add and run the tests")
    task_id = task["id"]
    _grant_pending(api_client, key, task_id)
    assert api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key)).status_code == 200
    assert _workspace_app_py(tmp_path, task_id).read_text() == (
        "def add(a, b):\n    return a - b\n"
    )
    results = api_client.get(f"/v1/tasks/{task_id}/results", headers=_h(key)).json()
    checkpoint_id = results["recovery"]["checkpoint_id"]

    requested = api_client.post(
        f"/v1/tasks/{task_id}/checkpoints/{checkpoint_id}/restore-request",
        headers=_h(key),
    )
    assert requested.status_code == 202, requested.text
    _grant_pending(api_client, key, task_id)
    assert api_client.post(f"/v1/tasks/{task_id}/execute", headers=_h(key)).status_code == 200
    assert _workspace_app_py(tmp_path, task_id).read_text() == APP_PY
    results = api_client.get(f"/v1/tasks/{task_id}/results", headers=_h(key)).json()
    assert results["recovery"]["taken"] == "checkpoint_restore"
    events = api_client.get(f"/v1/tasks/{task_id}/events", headers=_h(key)).json()["data"]
    assert "recovery.taken" in [e["event_type"] for e in events]
