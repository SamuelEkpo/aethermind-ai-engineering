"""Engineering Lab (Rev 2.0 Capability 9, T13) — store, service, API.

- store CRUD + ownership scoping for lab_experiments;
- test experiments execute through the broker against a stub
  sandbox provider (the real local sandbox is covered by the
  build-runner tests; here the contract under test is that the
  broker receives exactly the stack's planned command names and the
  outcome is recorded verbatim);
- api experiments run against an httpx MockTransport and refuse
  loopback targets before any request;
- debug experiments create a real kind="debug" task and mirror its
  terminal state;
- the API surface enforces ownership-as-404 and honest module states.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from apps.api.core import browser_harness, lab_service, persistence
from apps.api.core.config import settings
from apps.api.core.sandbox import BuildOutcome, SandboxProvider
from apps.api.core.task_store import TaskStore
from apps.api.main import create_app
from fastapi.testclient import TestClient

OWNER = "user-1"
NOW = "2026-12-09T00:00:00+00:00"
PASSWORD = "lab-password-123"


@pytest.fixture()
def store() -> TaskStore:
    return TaskStore(persistence.InMemoryBackend())


def _project(store: TaskStore) -> None:
    store.create_project(
        {
            "id": "proj-1",
            "owner_user_id": OWNER,
            "name": "P",
            "description": None,
            "default_runtime": "cloud",
            "status": "active",
            "created_at": NOW,
            "updated_at": NOW,
        }
    )


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def test_experiment_store_crud_and_ownership(store: TaskStore) -> None:
    _project(store)
    record = lab_service.create_experiment(
        store,
        owner_user_id=OWNER,
        project_id="proj-1",
        repository_id=None,
        kind="api",
        title="Probe example",
        inputs={"method": "GET", "url": "https://example.com/"},
    )
    assert record.status == "running"
    fetched = store.get_lab_experiment(OWNER, record.id)
    assert fetched is not None and fetched.input_data()["url"] == "https://example.com/"
    # Ownership-as-404: another owner sees nothing.
    assert store.get_lab_experiment("someone-else", record.id) is None
    listed, total = store.list_lab_experiments(OWNER, "proj-1", limit=10, offset=0)
    assert total == 1 and listed[0].id == record.id
    events = store._rows("audit_events", {"project_id": "proj-1"})
    assert any(e["event_type"] == "lab.experiment_created" for e in events)


# ---------------------------------------------------------------------------
# Test experiments through the broker (stub sandbox provider)
# ---------------------------------------------------------------------------


class _StubProvider(SandboxProvider):
    name = "stub"
    isolation = "stub isolation (test double)"

    def __init__(self, status: str = "passed") -> None:
        self._status = status
        self.seen_commands: list[str] = []

    def execute(
        self, *, files: Any, stack: str, tool: Any, plan: Any, **kwargs: Any
    ) -> BuildOutcome:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            commands = [name for name, _argv, _install in plan(Path(tmp))]
        self.seen_commands = commands
        return BuildOutcome(
            status=self._status,
            stack=stack,
            log_tail="stub run ok",
            commands=commands,
            sandbox=self.name,
            isolation=self.isolation,
        )


def test_test_experiment_runs_planned_commands_via_broker(store: TaskStore, tmp_path: Path) -> None:
    _project(store)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (repo / "test_app.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    record = lab_service.create_experiment(
        store,
        owner_user_id=OWNER,
        project_id="proj-1",
        repository_id="link-1",
        kind="test",
        title="Run the suite",
        inputs={},
    )
    provider = _StubProvider()
    finished = lab_service.run_test_experiment(
        store, record=record, repo_root=repo, provider=provider
    )
    assert finished.status == "completed"
    outputs = finished.output_data()
    assert outputs["build_status"] == "passed"
    assert outputs["stack"] == "python"
    # The broker was authorized exactly the stack's planned commands,
    # and what ran is what the record shows.
    assert provider.seen_commands == outputs["commands"]
    assert any("pytest" in c for c in outputs["commands"])
    assert outputs["isolation"] == "stub isolation (test double)"


def test_test_experiment_without_build_system_fails_honestly(
    store: TaskStore, tmp_path: Path
) -> None:
    _project(store)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    record = lab_service.create_experiment(
        store,
        owner_user_id=OWNER,
        project_id="proj-1",
        repository_id="link-1",
        kind="test",
        title="Nothing to run",
        inputs={},
    )
    finished = lab_service.run_test_experiment(
        store, record=record, repo_root=repo, provider=_StubProvider()
    )
    assert finished.status == "failed"
    assert finished.output_data()["reason"] == "no_build_system_detected"


# ---------------------------------------------------------------------------
# API experiments
# ---------------------------------------------------------------------------


_REAL_CLIENT = httpx.Client


def _mock_client() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True}, headers={"x-probe": "yes"})

    return _REAL_CLIENT(transport=httpx.MockTransport(handler))


def test_api_experiment_records_response_evidence(
    store: TaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(store)
    monkeypatch.setattr(browser_harness, "_resolve_ips", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(browser_harness, "validate_redirect_chain", lambda url: None)
    record = lab_service.create_experiment(
        store,
        owner_user_id=OWNER,
        project_id="proj-1",
        repository_id=None,
        kind="api",
        title="Probe",
        inputs={"method": "GET", "url": "https://example.com/health"},
    )
    finished = lab_service.run_api_experiment(store, record=record, client=_mock_client())
    assert finished.status == "completed"
    outputs = finished.output_data()
    assert outputs["status_code"] == 200
    assert outputs["headers"]["x-probe"] == "yes"
    assert json.loads(outputs["body_excerpt"]) == {"ok": True}
    assert outputs["elapsed_ms"] >= 0


def test_api_experiment_refuses_loopback(store: TaskStore) -> None:
    _project(store)
    record = lab_service.create_experiment(
        store,
        owner_user_id=OWNER,
        project_id="proj-1",
        repository_id=None,
        kind="api",
        title="Bad probe",
        inputs={"method": "GET", "url": "http://127.0.0.1:8000/admin"},
    )
    with pytest.raises(lab_service.LabError) as excinfo:
        lab_service.run_api_experiment(store, record=record, client=_mock_client())
    assert excinfo.value.code == "lab_target_blocked"


# ---------------------------------------------------------------------------
# Debug mirror
# ---------------------------------------------------------------------------


def test_debug_mirror_reflects_task_completion(store: TaskStore) -> None:
    _project(store)
    store.create_session(
        {
            "id": "sess-1",
            "project_id": "proj-1",
            "owner_user_id": OWNER,
            "title": None,
            "status": "active",
            "created_at": NOW,
            "updated_at": NOW,
        }
    )
    task = store.create_task(
        {
            "id": "task-1",
            "session_id": "sess-1",
            "project_id": "proj-1",
            "repository_id": "link-1",
            "owner_user_id": OWNER,
            "description": "boom",
            "kind": "debug",
            "status": "created",
            "current_plan_id": None,
            "failure_reason": None,
            "created_at": NOW,
            "updated_at": NOW,
        }
    )
    record = lab_service.create_experiment(
        store,
        owner_user_id=OWNER,
        project_id="proj-1",
        repository_id="link-1",
        kind="debug",
        title="Investigate boom",
        inputs={"session_id": "sess-1", "error_report": "boom"},
    )
    store.update_lab_experiment(OWNER, record.id, {"task_id": task.id})
    record = store.get_lab_experiment(OWNER, record.id)
    assert record is not None
    store.transition_task(task, to_status="completed")
    mirrored = lab_service.mirror_debug_status(store, record)
    assert mirrored.status == "completed"
    assert mirrored.output_data()["task_status"] == "completed"


# ---------------------------------------------------------------------------
# API surface
# ---------------------------------------------------------------------------


@pytest.fixture()
def api_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    from apps.api.core.security import hash_api_key

    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_key_for_tests"))
    monkeypatch.setattr(settings, "customer_workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(browser_harness, "_resolve_ips", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(browser_harness, "validate_redirect_chain", lambda url: None)

    def fake_client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        return _mock_client()

    monkeypatch.setattr(httpx, "Client", fake_client_factory)
    return TestClient(create_app())


def _user_key(client: TestClient, email: str) -> str:
    body = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD}).json()
    token = body["access_token"]
    key = client.post(
        "/v1/auth/keys",
        json={"label": "lab"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["api_key"]
    return str(key)


def _h(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


def test_lab_api_modules_and_api_experiment(api_client: TestClient) -> None:
    key = _user_key(api_client, "lab@example.com")
    project_id = api_client.post("/v1/projects", json={"name": "Lab"}, headers=_h(key)).json()["id"]

    modules = api_client.get(f"/v1/projects/{project_id}/lab/modules", headers=_h(key))
    assert modules.status_code == 200
    states = {m["slug"]: m["state"] for m in modules.json()["data"]}
    assert states["test"] == "available" and states["debug"] == "available"
    assert states["api"] == "available" and states["code"] == "planned"

    created = api_client.post(
        f"/v1/projects/{project_id}/lab/experiments",
        json={
            "kind": "api",
            "title": "Health probe",
            "inputs": {"method": "GET", "url": "https://example.com/health"},
        },
        headers=_h(key),
    )
    assert created.status_code == 201, created.text
    experiment = created.json()
    assert experiment["status"] == "completed"
    assert experiment["outputs"]["status_code"] == 200

    # Loopback is refused at creation, before any experiment exists.
    refused = api_client.post(
        f"/v1/projects/{project_id}/lab/experiments",
        json={"kind": "api", "title": "Bad", "inputs": {"url": "http://127.0.0.1:9/"}},
        headers=_h(key),
    )
    assert refused.status_code == 422
    assert refused.json()["code"] == "lab_target_blocked"

    # Cross-tenant: another user's key sees nothing.
    other = _user_key(api_client, "other@example.com")
    missing = api_client.get(
        f"/v1/projects/{project_id}/lab/experiments/{experiment['id']}", headers=_h(other)
    )
    assert missing.status_code == 404

    # Re-run from the record reproduces the experiment.
    rerun = api_client.post(
        f"/v1/projects/{project_id}/lab/experiments/{experiment['id']}/rerun",
        headers=_h(key),
    )
    assert rerun.status_code == 201, rerun.text
    assert rerun.json()["rerun_of_id"] == experiment["id"]
    assert rerun.json()["status"] == "completed"
