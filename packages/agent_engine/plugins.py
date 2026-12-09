"""Plugin tool bridge (Rev 2.0 Capability 10, T14).

Plugin tools enter the platform through the same tool registry as
native tools. A registered plugin's declared tools are addressed as
``plugin:<slug>:<tool>`` and carry the permission level the plugin's
manifest declared (P0–P3) — never more. This module is the pure,
store-shaped half of the bridge: it derives :class:`ToolSpec`
entries from an owner's plugin registrations + permission rows so
the planner can validate plugin actions exactly like native ones,
and builds the planner-prompt block that tells the model the tools
exist. The network half (calling the plugin's HTTP handler, SSRF
guards, failure isolation) lives in
``apps/api/core/plugin_service.py``; execution reaches it through
the executor's injected ``plugin_fn``, the same pattern as
``push_fn``.

A plugin tool is plannable/executable only while its registration
is ``active`` AND its permission row is granted. Anything else —
unknown slug, undeclared tool, revoked permission, disabled
plugin — resolves to no spec at all, so validation refuses it.
"""

from __future__ import annotations

from typing import Any

from packages.agent_engine.tools import ToolSpec

PLUGIN_PREFIX = "plugin:"


def parse_plugin_tool(name: str) -> tuple[str, str] | None:
    """Split ``plugin:<slug>:<tool>`` into (slug, tool), else None."""
    if not name.startswith(PLUGIN_PREFIX):
        return None
    rest = name[len(PLUGIN_PREFIX) :]
    slug, sep, tool = rest.partition(":")
    if not sep or not slug or not tool:
        return None
    return slug, tool


def is_plugin_tool(name: str) -> bool:
    return parse_plugin_tool(name) is not None


def plugin_tool_name(slug: str, tool: str) -> str:
    return f"{PLUGIN_PREFIX}{slug}:{tool}"


def plugin_tool_specs(store: Any, owner_user_id: str) -> dict[str, ToolSpec]:
    """ToolSpecs for every invocable plugin tool the owner has.

    Duck-typed over the store (the planner's existing pattern for
    optional store capabilities): a store without plugin support
    yields no specs.
    """
    list_plugins = getattr(store, "list_plugin_registrations", None)
    list_permissions = getattr(store, "list_plugin_permissions", None)
    if list_plugins is None or list_permissions is None:
        return {}
    specs: dict[str, ToolSpec] = {}
    for plugin in list_plugins(owner_user_id):
        if plugin.status != "active":
            continue
        manifest = plugin.manifest_data()
        descriptions = {
            str(t.get("name")): str(t.get("description") or "")
            for t in manifest.get("tools") or []
            if isinstance(t, dict)
        }
        for permission in list_permissions(plugin.id):
            if not permission.granted:
                continue
            full = plugin_tool_name(plugin.slug, permission.tool_name)
            specs[full] = ToolSpec(
                name=full,
                permission=permission.permission,
                description=(
                    f"Plugin tool from {plugin.name} ({plugin.slug} "
                    f"v{plugin.version}). " + descriptions.get(permission.tool_name, "")
                ).strip(),
                argument_schema={"type": "object", "properties": {}},
            )
    return specs


def plugin_prompt_block(specs: dict[str, ToolSpec]) -> str | None:
    """The planner-prompt block advertising the owner's plugin tools."""
    if not specs:
        return None
    lines = [
        "PLUGIN TOOLS (registered by the project owner through the "
        "AetherMind SDK; they execute through the same approval "
        "framework as native tools — P2/P3 plugin actions need the "
        "human's approval of this plan, exactly like native ones):"
    ]
    for name in sorted(specs):
        spec = specs[name]
        lines.append(f"- {name} ({spec.permission}) — {spec.description}")
    return "\n".join(lines)


__all__ = [
    "PLUGIN_PREFIX",
    "is_plugin_tool",
    "parse_plugin_tool",
    "plugin_prompt_block",
    "plugin_tool_name",
    "plugin_tool_specs",
]
