"""SDK & Plugin Ecosystem (Rev 2.0 Capability 10, T14).

Acceptance evidence, per the ticket:

- the reference plugin (sdk/reference_plugin) passes conformance
  through the real HTTP contract shape;
- a plugin requesting an undeclared capability is refused;
- a plugin exception leaves the task engine healthy (executor
  failure isolation: the plugin action's own record fails, the
  task completes);
- protected (P2/P3) tools cannot be invoked directly — they run
  only inside an approved task plan (approval framework);
- manifest validation, lifecycle (disable/delete), permission
  revocation, ownership scoping.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from apps.api.core import browser_harness, persistence, plugin_service
from apps.api.core.config import settings
from apps.api.core.customer_repos import IngestedRepo
from apps.api.core.plugin_service import PluginError
from apps.api.core.sandbox import BuildOutcome, SandboxProvider
from apps.api.core.task_store import TaskStore
from apps.api.main import create_app
from fastapi.testclient import TestClient
from packages.agent_engine import approvals as approval_engine
from packages.agent_engine import executor as executor_module
from packages.agent_engine import planner as planner_module
from packages.agent_engine import plugins as plugin_bridge
from packages.agent_engine import tools as registry
from packages.code_intelligence import RepoIndex

OWNER = "user-1"
NOW = "2026-12-09T00:00:00+00:00"
PASSWORD = "plugin-password-123"
ROOT = Path(__file__).resolve().parents[2]

MANIFEST: dict[str, Any] = {
    "name": "Word Tools",
    "slug": "word-tools",
    "version": "1.0.0",
    "description": "Text utilities.",
    "tools": [
        {
            "name": "word-count",
            "description": "Count words.",
            "permission": "P0",
            "handler": {"type": "http", "url": "https://plugins.example.test/word-tools"},
        },
        {
            "name": "shout",
            "description": "Upper-case text.",
            "permission": "P1",
            "handler": {"type": "http", "url": "https://plugins.example.test/word-tools"},
        },
        {
            "name": "notify",
            "description": "Record a notification.",
            "permission": "P2",
            "handler": {"type": "http", "url": "https://plugins.example.test/word-tools"},
        },
    ],
}


def _reference_handle() -> Any:
    spec = importlib.util.spec_from_file_location(
        "reference_plugin", ROOT / "sdk" / "reference_plugin" / "reference_plugin.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.handle


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_harness, "_resolve_ips", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(browser_harness, "validate_redirect_chain", lambda url: None)


_REAL_CLIENT = httpx.Client


def _transport_client(handle: Any) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content or b"{}")
        result = handle(str(payload.get("tool") or ""), dict(payload.get("arguments") or {}))
        status = 200 if "error" not in result else 404
        return httpx.Response(status, json=result)

    return _REAL_CLIENT(transport=httpx.MockTransport(handler))


@pytest.fixture()
def store() -> TaskStore:
    return TaskStore(persistence.InMemoryBackend())


# ---------------------------------------------------------------------------
# Manifest + registration
# ---------------------------------------------------------------------------


def test_manifest_validation_rejects_bad_manifests() -> None:
    with pytest.raises(PluginError):
        plugin_service.validate_manifest({"name": "X"})
    with pytest.raises(PluginError):
        plugin_service.validate_manifest({**MANIFEST, "version": "one"})
    with pytest.raises(PluginError):
        plugin_service.validate_manifest(
            {**MANIFEST, "tools": [{**MANIFEST["tools"][0], "permission": "P9"}]}
        )
    with pytest.raises(PluginError) as excinfo:
        plugin_service.validate_manifest(
            {
                **MANIFEST,
                "tools": [
                    {
                        **MANIFEST["tools"][0],
                        "handler": {"type": "http", "url": "http://plugins.example.test/x"},
                    }
                ],
            }
        )
    assert excinfo.value.code == "invalid_manifest"


def test_manifest_validation_refuses_private_handler() -> None:
    bad = {
        **MANIFEST,
        "tools": [
            {**MANIFEST["tools"][0], "handler": {"type": "http", "url": "https://127.0.0.1:9000/x"}}
        ],
    }
    with pytest.raises(PluginError) as excinfo:
        plugin_service.validate_manifest(bad)
    assert excinfo.value.code == "plugin_target_blocked"


def test_registration_persists_permissions(store: TaskStore) -> None:
    record = plugin_service.register_plugin(store, OWNER, MANIFEST)
    assert record.status == "active" and record.slug == "word-tools"
    rows = store.list_plugin_permissions(record.id)
    assert {(r.tool_name, r.permission, r.granted) for r in rows} == {
        ("word-count", "P0", True),
        ("shout", "P1", True),
        ("notify", "P2", True),
    }
    with pytest.raises(PluginError) as excinfo:
        plugin_service.register_plugin(store, OWNER, MANIFEST)
    assert excinfo.value.code == "plugin_slug_taken"
    # Owner scoping: another owner cannot see it.
    assert store.get_plugin_registration("someone-else", record.id) is None
    assert store.get_plugin_by_slug("someone-else", "word-tools") is None


def test_reference_manifest_is_valid() -> None:
    manifest = json.loads((ROOT / "sdk" / "reference_plugin" / "manifest.json").read_text())
    # The template host is a placeholder; swap in a resolvable public
    # host the way a developer would before registering.
    for tool in manifest["tools"]:
        tool["handler"]["url"] = "https://plugins.example.test/word-tools"
    normalised = plugin_service.validate_manifest(manifest)
    assert normalised["slug"] == "word-tools"
    assert [t["name"] for t in normalised["tools"]] == ["word-count", "shout", "notify"]


# ---------------------------------------------------------------------------
# Execution: conformance, refusal rules, isolation of failures
# ---------------------------------------------------------------------------


def test_reference_plugin_passes_conformance(
    store: TaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle = _reference_handle()
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: _transport_client(handle))
    record = plugin_service.register_plugin(store, OWNER, MANIFEST)
    result = plugin_service.run_conformance(store, OWNER, record)
    assert result["status"] == "passed"
    by_tool = {t["tool"]: t["status"] for t in result["tools"]}
    assert by_tool == {"word-count": "passed", "shout": "passed", "notify": "skipped_protected"}
    monkeypatch.setattr(httpx, "Client", real_client)


def test_undeclared_capability_is_refused(store: TaskStore) -> None:
    record = plugin_service.register_plugin(store, OWNER, MANIFEST)
    with pytest.raises(PluginError) as excinfo:
        plugin_service.execute_plugin_tool(store, OWNER, record, "rm-rf", {}, via="direct")
    assert excinfo.value.code == "capability_not_declared"


def test_protected_tool_refused_for_direct_invocation(store: TaskStore) -> None:
    record = plugin_service.register_plugin(store, OWNER, MANIFEST)
    with pytest.raises(PluginError) as excinfo:
        plugin_service.execute_plugin_tool(
            store, OWNER, record, "notify", {"message": "hi"}, via="direct"
        )
    assert excinfo.value.code == "approval_required"


def test_revoked_permission_and_disabled_plugin_are_refused(
    store: TaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle = _reference_handle()
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: _transport_client(handle))
    record = plugin_service.register_plugin(store, OWNER, MANIFEST)
    store.set_plugin_permission_granted(record.id, "word-count", granted=False)
    with pytest.raises(PluginError) as excinfo:
        plugin_service.execute_plugin_tool(store, OWNER, record, "word-count", {}, via="direct")
    assert excinfo.value.code == "capability_not_granted"
    store.update_plugin_registration(OWNER, record.id, {"status": "disabled"})
    disabled = store.get_plugin_registration(OWNER, record.id)
    assert disabled is not None
    with pytest.raises(PluginError) as excinfo:
        plugin_service.execute_plugin_tool(store, OWNER, disabled, "shout", {}, via="direct")
    assert excinfo.value.code == "plugin_disabled"


def test_crashing_plugin_returns_failed_outcome_not_exception(
    store: TaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(
        httpx, "Client", lambda *a, **k: _REAL_CLIENT(transport=httpx.MockTransport(boom))
    )
    record = plugin_service.register_plugin(store, OWNER, MANIFEST)
    outcome = plugin_service.execute_plugin_tool(
        store, OWNER, record, "word-count", {"text": "hi"}, via="direct"
    )
    assert outcome["status"] == "failed"
    assert "unreachable" in str(outcome["error"])


# ---------------------------------------------------------------------------
# Registry bridge: plugin tools validate only inside a planning pass
# ---------------------------------------------------------------------------


def test_plugin_tools_validate_only_with_dynamic_context(store: TaskStore) -> None:
    plugin_service.register_plugin(store, OWNER, MANIFEST)
    assert registry.validate_action("plugin:word-tools:notify", {}) is not None
    specs = plugin_bridge.plugin_tool_specs(store, OWNER)
    assert set(specs) == {
        "plugin:word-tools:word-count",
        "plugin:word-tools:shout",
        "plugin:word-tools:notify",
    }
    with registry.dynamic_tools(specs):
        assert registry.validate_action("plugin:word-tools:notify", {}) is None
        assert registry.get_tool("plugin:word-tools:notify").permission == "P2"  # type: ignore[union-attr]
    # And an undeclared plugin tool never validates.
    with registry.dynamic_tools(specs):
        assert registry.validate_action("plugin:word-tools:rm-rf", {}) is not None


# ---------------------------------------------------------------------------
# Executor: plugin action in an approved plan, failure isolation
# ---------------------------------------------------------------------------


class StubProvider(SandboxProvider):
    name = "stub"
    isolation = "test double"

    def available(self) -> tuple[bool, str]:
        return True, ""

    def execute(
        self,
        *,
        files: dict[str, str],
        stack: str,
        tool: Any,
        plan: Any,
        build_timeout_seconds: int,
        install_timeout_seconds: int,
    ) -> BuildOutcome:
        return BuildOutcome(
            status="passed",
            stack="python",
            log_tail="",
            commands=[],
            sandbox="stub",
            isolation=self.isolation,
        )


PLUGIN_PLAN = json.dumps(
    {
        "summary": "Notify via the plugin.",
        "steps": [{"id": "s1", "title": "Plugin step", "detail": ""}],
        "actions": [
            {
                "action_id": "x1",
                "step_id": "s1",
                "tool": "plugin:word-tools:notify",
                "arguments": {"message": "build finished"},
                "rationale": "Notify the owner.",
            },
        ],
        "patches": [],
    }
)


def _repo(tmp_path: Path) -> IngestedRepo:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    return IngestedRepo(
        repo_id="repo-1",
        git_url="https://example.com/r.git",
        root=tmp_path,
        size_bytes=64,
        index=RepoIndex.build(tmp_path),
        source="public",
    )


def _approved_plugin_task(store: TaskStore, repo: IngestedRepo) -> None:
    store.create_project(
        {
            "id": "p1",
            "owner_user_id": OWNER,
            "name": "P",
            "description": None,
            "default_runtime": "cloud",
            "status": "active",
            "created_at": NOW,
            "updated_at": NOW,
        }
    )
    store.create_session(
        {
            "id": "s1",
            "project_id": "p1",
            "owner_user_id": OWNER,
            "title": None,
            "status": "active",
            "created_at": NOW,
            "updated_at": NOW,
        }
    )
    store.create_task(
        {
            "id": "t1",
            "session_id": "s1",
            "project_id": "p1",
            "repository_id": "l1",
            "owner_user_id": OWNER,
            "description": "Notify when done",
            "kind": "feature",
            "status": "created",
            "current_plan_id": None,
            "failure_reason": None,
            "created_at": NOW,
            "updated_at": NOW,
        }
    )
    plugin_service.register_plugin(store, OWNER, MANIFEST)

    async def complete(prompt: str) -> str:
        assert "PLUGIN TOOLS" in prompt  # the plugin block reached the planner
        return PLUGIN_PLAN

    task = store.get_task(OWNER, "t1")
    assert task is not None
    asyncio.run(
        planner_module.run_planning(
            store,
            task=task,
            repo=repo,
            complete=complete,
            charge=lambda: None,
            model_name="double",
        )
    )
    task = store.get_task(OWNER, "t1")
    assert task is not None and task.current_plan_id
    plan = store.get_plan(OWNER, task.current_plan_id)
    assert plan is not None
    tools = {a["tool"] for a in plan.plan_data()["actions"]}
    assert "plugin:word-tools:notify" in tools
    approval = store.approval_for_plan(plan.id, ("pending",))
    assert approval is not None
    approval_engine.grant(store, task=task, approval=approval, decided_by=OWNER, note=None)


def test_plugin_action_executes_under_approval(store: TaskStore, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "src")
    _approved_plugin_task(store, repo)

    async def plugin_fn(owner: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        assert tool == "plugin:word-tools:notify"
        return {"status": "completed", "summary": "notified", "error": None}

    task = store.get_task(OWNER, "t1")
    assert task is not None
    summary = asyncio.run(
        executor_module.execute_task(
            store,
            task=task,
            repo=repo,
            provider=StubProvider(),
            plugin_fn=plugin_fn,
            workspace_root=tmp_path / "ws",
        )
    )
    by_tool = {r["tool"]: r["status"] for r in summary["results"]}
    assert by_tool["plugin:word-tools:notify"] == "completed"
    finished = store.get_task(OWNER, "t1")
    assert finished is not None and finished.status == "completed"
    events, _ = store.list_events(OWNER, "t1", limit=100)
    assert any(e.event_type == "plugin.tool_executed" for e in events)


def test_crashing_plugin_fails_its_record_not_the_task(store: TaskStore, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "src")
    _approved_plugin_task(store, repo)

    async def plugin_fn(owner: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("plugin exploded")

    task = store.get_task(OWNER, "t1")
    assert task is not None
    summary = asyncio.run(
        executor_module.execute_task(
            store,
            task=task,
            repo=repo,
            provider=StubProvider(),
            plugin_fn=plugin_fn,
            workspace_root=tmp_path / "ws",
        )
    )
    by_tool = {r["tool"]: r["status"] for r in summary["results"]}
    assert by_tool["plugin:word-tools:notify"] == "failed"
    finished = store.get_task(OWNER, "t1")
    assert finished is not None and finished.status == "completed"  # engine healthy
    executions = store.list_tool_executions(OWNER, "t1")
    plugin_exec = [e for e in executions if e.tool == "plugin:word-tools:notify"]
    assert plugin_exec and plugin_exec[0].status == "failed"
    assert "plugin exploded" in (plugin_exec[0].error or "")


# ---------------------------------------------------------------------------
# API surface
# ---------------------------------------------------------------------------


@pytest.fixture()
def api_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from apps.api.core.security import hash_api_key

    handle = _reference_handle()
    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_key_for_tests"))
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: _transport_client(handle))
    return TestClient(create_app())


def _user_key(client: TestClient, email: str) -> str:
    body = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD}).json()
    token = body["access_token"]
    key = client.post(
        "/v1/auth/keys", json={"label": "plugins"}, headers={"Authorization": f"Bearer {token}"}
    ).json()
    return str(key.get("api_key") or key.get("key"))


def test_plugin_api_lifecycle(api_client: TestClient) -> None:
    key = _user_key(api_client, "plugins@example.com")
    headers = {"X-API-Key": key}
    created = api_client.post("/v1/plugins", json={"manifest": MANIFEST}, headers=headers)
    assert created.status_code == 201, created.text
    plugin = created.json()
    assert plugin["slug"] == "word-tools" and plugin["status"] == "active"
    assert {t["name"] for t in plugin["tools"]} == {"word-count", "shout", "notify"}

    conformance = api_client.post(
        f"/v1/plugins/{plugin['id']}/conformance", json={}, headers=headers
    )
    assert conformance.status_code == 200
    assert conformance.json()["status"] == "passed"

    invoked = api_client.post(
        f"/v1/plugins/{plugin['id']}/tools/word-count/invoke",
        json={"arguments": {"text": "hello brave new world"}},
        headers=headers,
    )
    assert invoked.status_code == 200
    assert invoked.json()["status"] == "completed"
    assert '"words":4' in invoked.json()["body_excerpt"]

    protected = api_client.post(
        f"/v1/plugins/{plugin['id']}/tools/notify/invoke",
        json={"arguments": {"message": "hi"}},
        headers=headers,
    )
    assert protected.status_code == 403
    assert protected.json()["code"] == "approval_required"

    undeclared = api_client.post(
        f"/v1/plugins/{plugin['id']}/tools/rm-rf/invoke", json={"arguments": {}}, headers=headers
    )
    assert undeclared.status_code == 403
    assert undeclared.json()["code"] == "capability_not_declared"

    disabled = api_client.patch(
        f"/v1/plugins/{plugin['id']}", json={"status": "disabled"}, headers=headers
    )
    assert disabled.json()["status"] == "disabled"
    refused = api_client.post(
        f"/v1/plugins/{plugin['id']}/tools/word-count/invoke",
        json={"arguments": {"text": "x"}},
        headers=headers,
    )
    assert refused.status_code == 403
    assert refused.json()["code"] == "plugin_disabled"

    deleted = api_client.delete(f"/v1/plugins/{plugin['id']}", headers=headers)
    assert deleted.status_code == 200
    assert api_client.get(f"/v1/plugins/{plugin['id']}", headers=headers).status_code == 404

    # Ownership: another account's key sees none of it.
    other = _user_key(api_client, "plugins-other@example.com")
    assert api_client.get("/v1/plugins", headers={"X-API-Key": other}).json()["data"] == []
