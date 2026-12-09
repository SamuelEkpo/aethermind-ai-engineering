"""AetherMind SDK (contract v1) — a small, dependency-free client.

Talks to the AetherMind ``/v1`` API with an API key. Covers the
plugin ecosystem surface (register, list, conformance, invoke) plus
the minimal project/task calls a plugin developer needs to test
their integration end to end. The contract this client implements
is documented in ``docs/sdk.md``; the platform enforces it — this
client is a convenience, not a gate.

Usage::

    from aethermind_sdk import AetherMindClient

    client = AetherMindClient("https://aethermind-api-5xm2.onrender.com",
                              api_key="am_...")
    plugin = client.register_plugin(manifest_dict)
    print(client.run_conformance(plugin["id"]))
    print(client.invoke_tool(plugin["id"], "word-count", {"text": "hello"}))
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

SDK_VERSION = "1"


class AetherMindError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class AetherMindClient:
    def __init__(self, base_url: str, *, api_key: str) -> None:
        self._base = base_url.rstrip("/")
        self._api_key = api_key

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self._base + path,
            data=data,
            method=method,
            headers={
                "X-API-Key": self._api_key,
                "Content-Type": "application/json",
                "User-Agent": f"aethermind-sdk-python/{SDK_VERSION}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode()
            try:
                parsed = json.loads(payload)
                code = str(parsed.get("code") or "http_error")
                message = str(parsed.get("detail") or parsed.get("message") or payload)
            except ValueError:
                code, message = "http_error", payload
            raise AetherMindError(exc.code, code, message) from exc

    # -- plugin ecosystem -------------------------------------------------

    def plugin_spec(self) -> Any:
        return self._call("GET", "/v1/plugins/spec")

    def register_plugin(self, manifest: dict[str, Any]) -> Any:
        return self._call("POST", "/v1/plugins", {"manifest": manifest})

    def list_plugins(self) -> Any:
        return self._call("GET", "/v1/plugins")

    def get_plugin(self, plugin_id: str) -> Any:
        return self._call("GET", f"/v1/plugins/{plugin_id}")

    def set_plugin_status(self, plugin_id: str, status: str) -> Any:
        return self._call("PATCH", f"/v1/plugins/{plugin_id}", {"status": status})

    def set_tool_granted(self, plugin_id: str, tool: str, granted: bool) -> Any:
        return self._call("PATCH", f"/v1/plugins/{plugin_id}", {"permissions": {tool: granted}})

    def delete_plugin(self, plugin_id: str) -> Any:
        return self._call("DELETE", f"/v1/plugins/{plugin_id}")

    def run_conformance(self, plugin_id: str) -> Any:
        return self._call("POST", f"/v1/plugins/{plugin_id}/conformance", {})

    def invoke_tool(self, plugin_id: str, tool: str, arguments: dict[str, Any]) -> Any:
        return self._call(
            "POST", f"/v1/plugins/{plugin_id}/tools/{tool}/invoke", {"arguments": arguments}
        )

    # -- projects & tasks (integration testing) ---------------------------

    def list_projects(self) -> Any:
        return self._call("GET", "/v1/projects")

    def create_task(
        self, session_id: str, repository_id: str, description: str, kind: str = "feature"
    ) -> Any:
        return self._call(
            "POST",
            "/v1/tasks",
            {
                "session_id": session_id,
                "repository_id": repository_id,
                "description": description,
                "kind": kind,
            },
        )

    def get_task(self, task_id: str) -> Any:
        return self._call("GET", f"/v1/tasks/{task_id}")
