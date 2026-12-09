# AetherMind SDK & Plugin Contract — v1

Status: **live**. This document is the versioned contract between
AetherMind and external plugins. The platform enforces everything
stated here; the SDK clients are conveniences over the same rules.

## Concepts

A **plugin** is an external HTTPS service that offers **tools**.
A tool is addressed as `plugin:<slug>:<tool>` and carries a
permission level declared in the plugin's manifest:

| Level | Meaning | How it may run |
| --- | --- | --- |
| P0 | Read-only | Direct owner invocation, or in a task plan |
| P1 | Propose / transform, no side effects | Direct owner invocation, or in a task plan |
| P2 | Modify / execute | Only inside a task plan the owner **approved** |
| P3 | Destructive / secrets / deploy-class | Only inside a task plan the owner **approved** |

Plugins cannot bypass the approval framework: there is no API that
invokes a P2/P3 plugin tool outside an approved plan. Execution
never exceeds the level the manifest declared.

## The manifest

`POST /v1/plugins` with `{"manifest": {...}}`:

```json
{
  "name": "Word Tools",
  "slug": "word-tools",
  "version": "1.0.0",
  "description": "Text utilities.",
  "tools": [
    {
      "name": "word-count",
      "description": "Count words in arguments.text.",
      "permission": "P0",
      "handler": {"type": "http", "url": "https://your-host.example/word-tools"}
    }
  ]
}
```

Rules enforced at registration:

- `version` must be a semantic version; 1–10 tools per plugin.
- Slugs and tool names: lowercase letters, digits, hyphens.
- Handler URLs must be **public https** targets. Loopback, private,
  link-local and otherwise non-public addresses are refused
  (`plugin_target_blocked`) — the same SSRF policy as the rest of
  the platform.
- One registration per slug per owner (`plugin_slug_taken`).

Registration creates a permission row per declared tool, granted.
The owner can revoke a single tool's grant, disable the whole
plugin, or delete it (`PATCH` / `DELETE /v1/plugins/{id}`) at any
time; a disabled plugin's tools are refused everywhere.

## The invocation contract

For each call, the platform POSTs to the tool's handler URL:

```json
{"sdk": "1", "tool": "word-count", "plugin": "word-tools", "arguments": {"text": "hello world"}}
```

- Any **2xx** response is a success; the body is recorded
  (redacted, capped at 4 KB) as the tool result.
- Non-2xx, timeouts (20 s), and connection failures are failed
  invocations. **Failure isolation:** a failing plugin fails only
  its own invocation / plan-action record — never the task engine.
- Redirects are not followed.

Refusals you can rely on:

- Undeclared tool → `capability_not_declared` (403).
- Revoked grant → `capability_not_granted` (403).
- Disabled plugin → `plugin_disabled` (403).
- Direct invocation of a P2/P3 tool → `approval_required` (403).

## Conformance

`POST /v1/plugins/{id}/conformance` probes each P0/P1 tool with
`{"__conformance__": true}` as the arguments and reports per-tool
pass/fail with the handler's status and timing. P2/P3 tools are
reported `skipped_protected` — they are never probed directly.
A plugin whose invocable tools all answer 2xx passes.

## In task plans

When the task owner has active, granted plugin tools, the planner
is told about them (name, level, description) and may propose them
like native tools. They validate through the same tool registry,
bind into the same approval (the human approves the exact action
set), and execute through the executor with their own tool
execution records and a `plugin.tool_executed` event. Specialist
tool subsets apply to plugin tools exactly as to native ones.

## SDK clients

- Python (stdlib-only): `sdk/python/aethermind_sdk.py` —
  `AetherMindClient(base_url, api_key=...)` with `register_plugin`,
  `run_conformance`, `invoke_tool`, lifecycle helpers, and the
  minimal project/task calls for integration testing.
- Reference plugin (stdlib-only):
  `sdk/reference_plugin/reference_plugin.py` + `manifest.json` —
  replace `your-plugin-host.example` with your real public HTTPS
  host before registering.

## Versioning

The contract version is the `"sdk"` field (`"1"`). Breaking
changes ship as a new contract version; v1 manifests keep working
for as long as v1 is documented here as live.
