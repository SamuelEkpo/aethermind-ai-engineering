"""Transactional email via the Brevo HTTPS API.

Render's free tier blocks outbound SMTP, so delivery is HTTPS only:
``POST https://api.brevo.com/v3/smtp/email`` with the ``api-key``
header. The provider is *configured* iff both ``BREVO_API_KEY`` and
``BREVO_SENDER`` are set (see ``Settings.email_provider_configured``);
the sender must be a verified sender on the Brevo account.

Honesty contract: :func:`send_email` returns an :class:`EmailResult`
whose ``sent`` is True only when Brevo accepted the message (2xx).
No provider, a transport error, or a Brevo rejection all return
``sent=False`` with a machine-readable ``reason`` — callers must
never claim an email was sent on a False result. Every outcome is
logged as a structured event (``email_sent`` / ``email_not_sent``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import httpx
import structlog

from apps.api.core.config import settings

log = structlog.get_logger(__name__)

BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"
_SEND_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class EmailResult:
    sent: bool
    # ok | no_provider | transport_error | provider_rejected
    reason: str


class Transport(Protocol):
    def __call__(self, to: str, subject: str, html: str, text: str) -> EmailResult: ...


def provider_configured() -> bool:
    return settings.email_provider_configured


def _brevo_transport(to: str, subject: str, html: str, text: str) -> EmailResult:
    """The real Brevo HTTPS transport. Never raises."""
    try:
        response = httpx.post(
            BREVO_API_URL,
            headers={"api-key": settings.brevo_api_key, "Content-Type": "application/json"},
            json={
                "sender": {"email": settings.brevo_sender},
                "to": [{"email": to}],
                "subject": subject,
                "htmlContent": html,
                "textContent": text,
            },
            timeout=_SEND_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        log.warning("email_transport_error", error=repr(exc))
        return EmailResult(sent=False, reason="transport_error")
    if 200 <= response.status_code < 300:
        return EmailResult(sent=True, reason="ok")
    log.warning("email_provider_rejected", status_code=response.status_code)
    return EmailResult(sent=False, reason="provider_rejected")


def send_email(
    to: str,
    subject: str,
    html: str,
    text: str,
    *,
    transport: Transport | None = None,
) -> EmailResult:
    """Send one transactional email; report the outcome honestly.

    With no provider configured the send is skipped and the result
    says so (``no_provider``) — nothing is claimed sent.
    """
    if not provider_configured():
        log.info("email_not_sent", reason="no_provider", subject=subject)
        return EmailResult(sent=False, reason="no_provider")
    result = (transport or _brevo_transport)(to, subject, html, text)
    if result.sent:
        log.info("email_sent", subject=subject)
    else:
        log.warning("email_not_sent", reason=result.reason, subject=subject)
    return result


__all__ = ["BREVO_API_URL", "EmailResult", "Transport", "provider_configured", "send_email"]
