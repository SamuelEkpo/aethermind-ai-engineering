"""Secret redaction (Technical Spec V3 §9.3).

One filter, applied before persistence to every free-text or JSON
field that could carry a secret: tool arguments/results, errors,
build/test log tails, failure reasons and audit payloads. GitHub
tokens are never passed to the planner, the sandbox or any prompt at
all — this filter is the second line of defence, not the first.
"""

from __future__ import annotations

import re
from typing import Any

_REDACTED = "[REDACTED]"

_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        # GitHub tokens (classic, fine-grained, OAuth, app, refresh).
        r"gh[pousr]_[A-Za-z0-9_]{20,}",
        r"github_pat_[A-Za-z0-9_]{20,}",
        # OpenAI / Anthropic style keys.
        r"sk-[A-Za-z0-9_\-]{20,}",
        r"sk-ant-[A-Za-z0-9_\-]{20,}",
        # OpenRouter keys.
        r"sk-or-v1-[A-Za-z0-9]{20,}",
        # AWS access keys.
        r"AKIA[0-9A-Z]{16}",
        # JWTs.
        r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}",
        # Bearer / Authorization header values.
        r"(?i)(bearer\s+)[A-Za-z0-9._\-]{16,}",
        # PEM private key blocks.
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
        # key=value style secrets.
        r"(?i)((?:api[_-]?key|secret|password|passwd|access[_-]?token|auth[_-]?token)"
        r"\s*[:=]\s*)[^\s\"',;]{6,}",
    )
)

_SECRET_KEY_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "password",
        "passwd",
        "token",
        "access_token",
        "auth_token",
        "authorization",
        "github_token",
        "private_key",
        "client_secret",
    }
)


def redact_text(text: str) -> str:
    """Replace anything that looks like a secret with ``[REDACTED]``."""
    if not text:
        return text
    redacted = text
    for pattern in _PATTERNS:
        if pattern.groups:
            redacted = pattern.sub(lambda m: f"{m.group(1)}{_REDACTED}", redacted)
        else:
            redacted = pattern.sub(_REDACTED, redacted)
    return redacted


def redact_value(value: Any) -> Any:
    """Recursively redact strings inside dicts/lists; values under
    secret-named keys are replaced wholesale."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _SECRET_KEY_NAMES:
                out[key] = _REDACTED
            else:
                out[key] = redact_value(item)
        return out
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [redact_value(item) for item in value]
    return value


__all__ = ["redact_text", "redact_value"]
