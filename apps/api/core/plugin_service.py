"""SDK & Plugin Ecosystem service (Rev 2.0 Capability 10, T14).

Plugins are external services that speak a versioned HTTP tool
contract (SDK contract v1, ``docs/sdk.md``). A plugin registers a
manifest declaring its tools, each with a permission level (P0–P3)
and an HTTPS handler endpoint. Registration writes one
``plugin_permissions`` row per declared tool; a tool can be invoked
only while its plugin is active and its permission row is granted —
undeclared capabilities are refused by construction, and execution
never exceeds the declared level.

Execution paths, both through :func:`execute_plugin_tool`:

- Direct invocation (owner-authenticated API): P0/P1 tools only.
  P2/P3 tools are refused with ``approval_required`` — protected
  plugin tools run only inside a task plan the owner approved,
  through the executor, exactly like native protected tools.
  Plugins cannot bypass the approval framework.
- Executor invocation: the executor calls the injected runner,
  which lands here; the approval was already consumed by the
  executor before any action ran.

Failure isolation: a plugin that errors, times out or returns
garbage produces a failed result for that invocation — never an
exception into the orchestrator. Handler URLs are SSRF-guarded with
the platform's public-target validation (loopback/private refused),
redirects are not followed to unvalidated targets, and responses
are redacted and capped before being recorded or returned.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

import httpx
import structlog
from packages.agent_engine import plugins as plugin_bridge

from apps.api.core import browser_harness
from apps.api.core.redaction import redact_text
from apps.api.core.task_store import PluginRegistrationRecord, TaskStore

log = structlog.get_logger(__name__)

SDK_CONTRACT_VERSION = "1"
PLUGIN_TIMEOUT_SECONDS = 20.0
_BODY_CAP = 4096
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,60}$")
_TOOL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,60}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
PERMISSION_LEVELS = ("P0", "P1", "P2", "P3")


class PluginError(Exception):
    """A plugin-domain refusal with a stable machine-readable code."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug[:60].rstrip("-")


def validate_manifest(manifest: Any) -> dict[str, Any]:
    """Validate an SDK v1 manifest; return it normalised.

    Raises PluginError (``invalid_manifest``) on any violation —
    including a handler URL that is not a public HTTPS target.
    """
    if not isinstance(manifest, dict):
        raise PluginError("invalid_manifest", "Manifest must be a JSON object.")
    name = str(manifest.get("name") or "").strip()
    if not name or len(name) > 120:
        raise PluginError("invalid_manifest", "Manifest name is required (max 120 chars).")
    version = str(manifest.get("version") or "").strip()
    if not _VERSION_RE.match(version):
        raise PluginError(
            "invalid_manifest", "Manifest version must be a semantic version (e.g. 1.0.0)."
        )
    slug = str(manifest.get("slug") or "").strip() or slugify(name)
    if not _SLUG_RE.match(slug):
        raise PluginError(
            "invalid_manifest",
            "Plugin slug must be lowercase letters, digits and hyphens (2–61 chars).",
        )
    tools = manifest.get("tools")
    if not isinstance(tools, list) or not 1 <= len(tools) <= 10:
        raise PluginError("invalid_manifest", "Manifest must declare between 1 and 10 tools.")
    seen: set[str] = set()
    normalised_tools: list[dict[str, Any]] = []
    for raw in tools:
        if not isinstance(raw, dict):
            raise PluginError("invalid_manifest", "Each tool entry must be an object.")
        tool_name = str(raw.get("name") or "").strip()
        if not _TOOL_RE.match(tool_name):
            raise PluginError(
                "invalid_manifest",
                f"Tool name {tool_name!r} must be lowercase letters, digits and hyphens.",
            )
        if tool_name in seen:
            raise PluginError("invalid_manifest", f"Duplicate tool name: {tool_name}.")
        seen.add(tool_name)
        permission = str(raw.get("permission") or "").strip().upper()
        if permission not in PERMISSION_LEVELS:
            raise PluginError(
                "invalid_manifest",
                f"Tool {tool_name}: permission must be one of P0, P1, P2, P3.",
            )
        handler = raw.get("handler")
        if not isinstance(handler, dict) or handler.get("type") != "http":
            raise PluginError(
                "invalid_manifest",
                f"Tool {tool_name}: handler must be an object with type 'http'.",
            )
        url = str(handler.get("url") or "").strip()
        if not url.startswith("https://"):
            raise PluginError("invalid_manifest", f"Tool {tool_name}: handler URL must use https.")
        try:
            browser_harness.validate_target_url(url)
        except ValueError as exc:
            raise PluginError(
                "plugin_target_blocked", f"Tool {tool_name}: {exc}", status_code=422
            ) from exc
        normalised_tools.append(
            {
                "name": tool_name,
                "description": str(raw.get("description") or "")[:500],
                "permission": permission,
                "handler": {"type": "http", "url": url, "method": "POST"},
            }
        )
    return {
        "sdk": SDK_CONTRACT_VERSION,
        "name": name,
        "slug": slug,
        "version": version,
        "description": str(manifest.get("description") or "")[:1000],
        "tools": normalised_tools,
    }


def register_plugin(
    store: TaskStore, owner_user_id: str, manifest: Any
) -> PluginRegistrationRecord:
    """Validate + persist a plugin and its declared permissions."""
    normalised = validate_manifest(manifest)
    if store.get_plugin_by_slug(owner_user_id, normalised["slug"]) is not None:
        raise PluginError(
            "plugin_slug_taken",
            f"A plugin with slug {normalised['slug']!r} is already registered.",
            status_code=409,
        )
    now = _now_iso()
    record = store.create_plugin_registration(
        {
            "id": str(uuid.uuid4()),
            "owner_user_id": owner_user_id,
            "name": normalised["name"],
            "slug": normalised["slug"],
            "version": normalised["version"],
            "description": normalised["description"],
            "manifest_json": json.dumps(normalised, sort_keys=True),
            "status": "active",
            "created_at": now,
            "updated_at": now,
        }
    )
    for tool in normalised["tools"]:
        store.create_plugin_permission(
            {
                "id": str(uuid.uuid4()),
                "plugin_id": record.id,
                "tool_name": tool["name"],
                "permission": tool["permission"],
                "granted": True,
            }
        )
    store.append_event(
        owner_user_id=owner_user_id,
        project_id=None,
        session_id=None,
        task_id=None,
        plan_id=None,
        approval_id=None,
        event_type="plugin.registered",
        actor="owner",
        payload={
            "plugin_id": record.id,
            "slug": record.slug,
            "version": record.version,
            "tools": [t["name"] for t in normalised["tools"]],
        },
    )
    return record


def _resolve_tool(
    store: TaskStore, owner_user_id: str, plugin: PluginRegistrationRecord, tool_name: str
) -> dict[str, Any]:
    """The declared tool entry, enforcing active + granted + declared."""
    if plugin.status != "active":
        raise PluginError(
            "plugin_disabled",
            "This plugin is disabled; its tools cannot be invoked.",
            status_code=403,
        )
    manifest = plugin.manifest_data()
    declared = {str(t.get("name")): t for t in manifest.get("tools") or [] if isinstance(t, dict)}
    if tool_name not in declared:
        raise PluginError(
            "capability_not_declared",
            f"Tool {tool_name!r} is not declared in this plugin's manifest; "
            "undeclared capabilities are refused.",
            status_code=403,
        )
    granted = {p.tool_name: p for p in store.list_plugin_permissions(plugin.id)}
    permission_row = granted.get(tool_name)
    if permission_row is None or not permission_row.granted:
        raise PluginError(
            "capability_not_granted",
            f"Permission for tool {tool_name!r} is not granted.",
            status_code=403,
        )
    tool = dict(declared[tool_name])
    tool["permission"] = permission_row.permission
    return tool


def execute_plugin_tool(
    store: TaskStore,
    owner_user_id: str,
    plugin: PluginRegistrationRecord,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    via: str,
) -> dict[str, Any]:
    """Invoke one plugin tool through the HTTP contract.

    ``via`` is "direct" (owner API call — P0/P1 only) or "executor"
    (an approved task plan — any declared level). Returns an outcome
    dict; plugin-side failures are outcomes, not exceptions.
    """
    tool = _resolve_tool(store, owner_user_id, plugin, tool_name)
    permission = str(tool["permission"])
    if via == "direct" and permission in ("P2", "P3"):
        raise PluginError(
            "approval_required",
            f"Tool {tool_name!r} is {permission}: protected plugin tools run only "
            "inside a task plan the owner approved — they cannot be invoked "
            "directly. Add it to a task plan and approve the plan.",
            status_code=403,
        )
    handler = tool["handler"]
    url = str(handler["url"])
    payload = {
        "sdk": SDK_CONTRACT_VERSION,
        "tool": tool_name,
        "plugin": plugin.slug,
        "arguments": arguments,
    }
    started = time.monotonic()
    try:
        with httpx.Client(timeout=PLUGIN_TIMEOUT_SECONDS, follow_redirects=False) as client:
            response = client.post(url, json=payload)
        elapsed_ms = round((time.monotonic() - started) * 1000)
        body = redact_text(response.text or "")[:_BODY_CAP]
        if 200 <= response.status_code < 300:
            return {
                "status": "completed",
                "summary": f"{plugin.slug}:{tool_name} responded {response.status_code} in {elapsed_ms} ms",
                "error": None,
                "status_code": response.status_code,
                "elapsed_ms": elapsed_ms,
                "body_excerpt": body,
            }
        return {
            "status": "failed",
            "summary": None,
            "error": f"plugin handler responded HTTP {response.status_code}",
            "status_code": response.status_code,
            "elapsed_ms": elapsed_ms,
            "body_excerpt": body,
        }
    except Exception as exc:  # noqa: BLE001 - plugin failure isolation
        elapsed_ms = round((time.monotonic() - started) * 1000)
        return {
            "status": "failed",
            "summary": None,
            "error": f"plugin handler unreachable: {exc.__class__.__name__}: {exc}"[:500],
            "status_code": None,
            "elapsed_ms": elapsed_ms,
            "body_excerpt": "",
        }


async def run_plugin_action(
    store: TaskStore, owner_user_id: str, tool_name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """The executor's plugin runner (injected as ``plugin_fn``).

    Resolves ``plugin:<slug>:<tool>`` against the owner's registry
    and executes it under the approval the executor already consumed.
    Refusals come back as failed outcomes so a bad plugin action
    fails its own execution record, never the task.
    """
    parsed = plugin_bridge.parse_plugin_tool(tool_name)
    if parsed is None:
        return {"status": "failed", "summary": None, "error": f"malformed plugin tool: {tool_name}"}
    slug, tool = parsed
    plugin = store.get_plugin_by_slug(owner_user_id, slug)
    if plugin is None:
        return {
            "status": "failed",
            "summary": None,
            "error": f"plugin {slug!r} is not registered for this owner",
        }
    try:
        outcome = execute_plugin_tool(store, owner_user_id, plugin, tool, arguments, via="executor")
    except PluginError as exc:
        return {"status": "failed", "summary": None, "error": f"{exc.code}: {exc.message}"}
    return {"status": outcome["status"], "summary": outcome["summary"], "error": outcome["error"]}


def run_conformance(
    store: TaskStore, owner_user_id: str, plugin: PluginRegistrationRecord
) -> dict[str, Any]:
    """Probe the plugin's invocable tools against the SDK contract.

    P0/P1 tools receive the conformance probe payload and must answer
    2xx. P2/P3 tools are never probed directly (the approval gate) —
    they are reported ``skipped_protected`` with the manifest-level
    checks (declared, granted, handler shape) already enforced at
    registration. A crashing plugin fails its own conformance entry;
    the platform stays healthy.
    """
    results: list[dict[str, Any]] = []
    manifest = plugin.manifest_data()
    for tool in manifest.get("tools") or []:
        name = str(tool.get("name"))
        permission = str(tool.get("permission"))
        if permission in ("P2", "P3"):
            results.append(
                {
                    "tool": name,
                    "permission": permission,
                    "status": "skipped_protected",
                    "detail": "protected tools are not probed directly; they run under task approvals",
                }
            )
            continue
        outcome = execute_plugin_tool(
            store,
            owner_user_id,
            plugin,
            name,
            {"__conformance__": True},
            via="direct",
        )
        results.append(
            {
                "tool": name,
                "permission": permission,
                "status": "passed" if outcome["status"] == "completed" else "failed",
                "detail": outcome["summary"] or outcome["error"] or "",
                "status_code": outcome["status_code"],
                "elapsed_ms": outcome["elapsed_ms"],
            }
        )
    probed = [r for r in results if r["status"] in ("passed", "failed")]
    passed = all(r["status"] == "passed" for r in probed) and bool(probed)
    return {
        "plugin_id": plugin.id,
        "slug": plugin.slug,
        "sdk": SDK_CONTRACT_VERSION,
        "status": "passed" if passed else "failed",
        "tools": results,
    }


def plugin_view(store: TaskStore, plugin: PluginRegistrationRecord) -> dict[str, Any]:
    permissions = {
        p.tool_name: {"permission": p.permission, "granted": p.granted}
        for p in store.list_plugin_permissions(plugin.id)
    }
    manifest = plugin.manifest_data()
    tools = []
    for tool in manifest.get("tools") or []:
        name = str(tool.get("name"))
        row = permissions.get(name, {})
        tools.append(
            {
                "name": name,
                "description": tool.get("description") or "",
                "permission": row.get("permission", tool.get("permission")),
                "granted": bool(row.get("granted", False)),
                "handler": tool.get("handler"),
                "address": plugin_bridge.plugin_tool_name(plugin.slug, name),
            }
        )
    return {
        "id": plugin.id,
        "name": plugin.name,
        "slug": plugin.slug,
        "version": plugin.version,
        "description": plugin.description,
        "status": plugin.status,
        "sdk": manifest.get("sdk", SDK_CONTRACT_VERSION),
        "tools": tools,
        "created_at": plugin.created_at,
        "updated_at": plugin.updated_at,
    }


MANIFEST_SPEC: dict[str, Any] = {
    "sdk": SDK_CONTRACT_VERSION,
    "manifest": {
        "name": "string, required, max 120 chars",
        "slug": "string, optional (derived from name); lowercase letters, digits, hyphens",
        "version": "semantic version, required (e.g. 1.0.0)",
        "description": "string, optional",
        "tools": "1–10 entries: {name, description, permission (P0–P3), handler: {type: 'http', url: https public URL}}",
    },
    "invocation": {
        "method": "POST",
        "body": {
            "sdk": SDK_CONTRACT_VERSION,
            "tool": "<tool name>",
            "plugin": "<slug>",
            "arguments": "object",
        },
        "response": "2xx = success; the response body is recorded (redacted, capped) as the tool result",
        "rules": [
            "P0/P1 tools may be invoked directly by the owner; P2/P3 tools run only inside an approved task plan",
            "undeclared tools are refused; a disabled plugin's tools are refused",
            "handler URLs must be public https targets; loopback/private addresses are refused",
            "plugin failures fail their own invocation/execution record only — never the platform",
        ],
    },
}
