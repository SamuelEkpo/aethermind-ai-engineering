"""Reference plugin for the AetherMind SDK (contract v1).

A dependency-free (stdlib-only) HTTP service implementing the
plugin tool contract: the platform POSTs
``{"sdk": "1", "tool": <name>, "plugin": <slug>, "arguments": {...}}``
to the tool's handler URL, and a 2xx JSON response is the tool
result. Run it behind any public HTTPS host, put that host into
``manifest.json``, and register the manifest with the SDK or the
workspace Plugins tab.

Tools:
- ``word-count`` (P0, read-only): word/character counts for
  ``arguments.text``.
- ``shout`` (P1, propose): an upper-cased rendering of
  ``arguments.text`` — a proposal-style transform, no side effects.
- ``notify`` (P2, protected): appends a notification line to a
  local file. Protected tools are never probed by conformance and
  never invoked directly; they run only inside an approved task
  plan — this one demonstrates why: it has a side effect.

``handle(tool, arguments)`` is the pure contract function; the
``http.server`` wrapper below is only a transport. The platform's
conformance test exercises ``handle`` through the same request
shape the platform sends.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

NOTIFY_LOG = Path(__file__).with_name("notifications.log")


def handle(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if tool == "word-count":
        text = str(arguments.get("text") or "")
        return {
            "words": len(text.split()),
            "characters": len(text),
            "lines": text.count("\n") + 1 if text else 0,
        }
    if tool == "shout":
        text = str(arguments.get("text") or "")
        return {"text": text.upper()}
    if tool == "notify":
        message = str(arguments.get("message") or "")
        if not message:
            return {"recorded": False, "reason": "arguments.message is required"}
        with NOTIFY_LOG.open("a", encoding="utf-8") as fh:
            fh.write(message + "\n")
        return {"recorded": True}
    return {"error": f"unknown tool: {tool}"}


def main() -> None:  # pragma: no cover - manual run entry point
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib naming
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                payload = {}
            result = handle(str(payload.get("tool") or ""), dict(payload.get("arguments") or {}))
            status = 200 if "error" not in result else 404
            body = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            pass

    HTTPServer(("127.0.0.1", 8765), Handler).serve_forever()


if __name__ == "__main__":
    main()
