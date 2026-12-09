"""SDK & Plugin Ecosystem API (Rev 2.0 Capability 10, T14).

Owner-scoped plugin management: register a plugin from its SDK v1
manifest, list/inspect registrations with their declared
permissions, enable/disable, revoke a single tool's permission,
delete, run the conformance probe, and invoke P0/P1 tools directly.
Protected (P2/P3) plugin tools are refused here by design — they
execute only inside an approved task plan through the executor
(see ``apps/api/core/plugin_service.py``).
"""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from apps.api.core import plugin_service
from apps.api.core.plugin_service import PluginError
from apps.api.routes import task_common as tc

router = APIRouter(tags=["plugins"])
log = structlog.get_logger(__name__)


class PluginRegister(BaseModel):
    manifest: dict[str, Any]


class PluginPatch(BaseModel):
    status: str | None = Field(default=None, pattern="^(active|disabled)$")
    permissions: dict[str, bool] | None = None


class ToolInvoke(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


def _owner_and_store(request: Request) -> tuple[Any, Any, JSONResponse | None]:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return None, None, owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return None, None, store
    return owner, store, None


def _plugin_or_404(store: Any, owner_id: str, plugin_id: str) -> tuple[Any, JSONResponse | None]:
    plugin = store.get_plugin_registration(owner_id, plugin_id)
    if plugin is None:
        return None, tc.error(404, "plugin_not_found", "Plugin not found.")
    return plugin, None


@router.get("/v1/plugins/spec")
async def plugin_spec(request: Request) -> Any:
    owner, _store, err = _owner_and_store(request)
    if err is not None:
        return err
    return {"data": plugin_service.MANIFEST_SPEC}


@router.get("/v1/plugins")
async def list_plugins(request: Request) -> Any:
    owner, store, err = _owner_and_store(request)
    if err is not None:
        return err
    plugins = store.list_plugin_registrations(owner.id)
    return {
        "data": [plugin_service.plugin_view(store, p) for p in plugins],
        "total": len(plugins),
    }


@router.post("/v1/plugins", status_code=201)
async def register_plugin(request: Request, body: PluginRegister) -> Any:
    owner, store, err = _owner_and_store(request)
    if err is not None:
        return err
    try:
        record = plugin_service.register_plugin(store, owner.id, body.manifest)
    except PluginError as exc:
        return tc.error(exc.status_code, exc.code, exc.message)
    return plugin_service.plugin_view(store, record)


@router.get("/v1/plugins/{plugin_id}")
async def get_plugin(request: Request, plugin_id: str) -> Any:
    owner, store, err = _owner_and_store(request)
    if err is not None:
        return err
    plugin, err = _plugin_or_404(store, owner.id, plugin_id)
    if err is not None:
        return err
    return plugin_service.plugin_view(store, plugin)


@router.patch("/v1/plugins/{plugin_id}")
async def patch_plugin(request: Request, plugin_id: str, body: PluginPatch) -> Any:
    owner, store, err = _owner_and_store(request)
    if err is not None:
        return err
    plugin, err = _plugin_or_404(store, owner.id, plugin_id)
    if err is not None:
        return err
    if body.status is not None:
        store.update_plugin_registration(
            owner.id, plugin_id, {"status": body.status, "updated_at": tc.now_iso()}
        )
        store.append_event(
            owner_user_id=owner.id,
            project_id=None,
            session_id=None,
            task_id=None,
            plan_id=None,
            approval_id=None,
            event_type="plugin.status_changed",
            actor="owner",
            payload={"plugin_id": plugin_id, "slug": plugin.slug, "status": body.status},
        )
    if body.permissions:
        declared = {p.tool_name for p in store.list_plugin_permissions(plugin_id)}
        for tool_name, granted in body.permissions.items():
            if tool_name not in declared:
                return tc.error(
                    422,
                    "capability_not_declared",
                    f"Tool {tool_name!r} is not declared by this plugin.",
                )
            store.set_plugin_permission_granted(plugin_id, tool_name, granted=granted)
    updated = store.get_plugin_registration(owner.id, plugin_id)
    return plugin_service.plugin_view(store, updated)


@router.delete("/v1/plugins/{plugin_id}")
async def delete_plugin(request: Request, plugin_id: str) -> Any:
    owner, store, err = _owner_and_store(request)
    if err is not None:
        return err
    plugin, err = _plugin_or_404(store, owner.id, plugin_id)
    if err is not None:
        return err
    store.delete_plugin_registration(owner.id, plugin_id)
    store.append_event(
        owner_user_id=owner.id,
        project_id=None,
        session_id=None,
        task_id=None,
        plan_id=None,
        approval_id=None,
        event_type="plugin.deleted",
        actor="owner",
        payload={"plugin_id": plugin_id, "slug": plugin.slug},
    )
    return {"deleted": True, "id": plugin_id}


@router.post("/v1/plugins/{plugin_id}/conformance")
async def plugin_conformance(request: Request, plugin_id: str) -> Any:
    owner, store, err = _owner_and_store(request)
    if err is not None:
        return err
    plugin, err = _plugin_or_404(store, owner.id, plugin_id)
    if err is not None:
        return err
    try:
        return plugin_service.run_conformance(store, owner.id, plugin)
    except PluginError as exc:
        return tc.error(exc.status_code, exc.code, exc.message)


@router.post("/v1/plugins/{plugin_id}/tools/{tool_name}/invoke")
async def invoke_tool(request: Request, plugin_id: str, tool_name: str, body: ToolInvoke) -> Any:
    owner, store, err = _owner_and_store(request)
    if err is not None:
        return err
    plugin, err = _plugin_or_404(store, owner.id, plugin_id)
    if err is not None:
        return err
    try:
        outcome = plugin_service.execute_plugin_tool(
            store, owner.id, plugin, tool_name, body.arguments, via="direct"
        )
    except PluginError as exc:
        return tc.error(exc.status_code, exc.code, exc.message)
    store.append_event(
        owner_user_id=owner.id,
        project_id=None,
        session_id=None,
        task_id=None,
        plan_id=None,
        approval_id=None,
        event_type="plugin.tool_invoked",
        actor="owner",
        payload={
            "plugin_id": plugin_id,
            "slug": plugin.slug,
            "tool": tool_name,
            "status": outcome["status"],
            "via": "direct",
        },
    )
    return outcome
