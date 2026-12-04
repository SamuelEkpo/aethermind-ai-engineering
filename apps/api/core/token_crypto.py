"""Encryption at rest for stored third-party access tokens (audit H-2).

GitHub Connect access tokens are the largest-blast-radius credential
in the system: ``repo`` scope, read/write, no expiry. They used to sit
in the ``github_connections`` table as plaintext, so any database
disclosure (backup, SQL injection elsewhere, a leaked connection
string) handed out write access to every connected customer's
repositories. Passwords are bcrypt-hashed and API keys are SHA-256
hashes; tokens cannot be hashed (the API must present them to
GitHub), so they are encrypted instead.

Scheme: Fernet (AES-128-CBC + HMAC-SHA256, from ``cryptography`` —
already a runtime dependency via ``pyjwt[crypto]``) with a key
derived from ``SECRET_KEY`` by SHA-256 over a domain-separation
label. Deriving from the session secret is the trade the audit
accepted: no new env var Samuel must set before this can ship, and
the production boot guard already refuses a placeholder/short
``SECRET_KEY``. (A dedicated ``TOKEN_ENCRYPTION_KEY`` env var remains
a possible future split; rotating ``SECRET_KEY`` invalidates stored
tokens either way — affected customers simply reconnect, and
:func:`decrypt_token` failures surface as "not connected" rather
than a crash.)

Stored form is ``enc:v1:<fernet token>`` so legacy plaintext rows
(written before this shipped) are distinguishable: reads return them
as-is, and a startup migration rewrites them encrypted (see
``persistence`` — ``migrate_github_connection_tokens``).
"""

from __future__ import annotations

import base64
import hashlib

import structlog
from cryptography.fernet import Fernet, InvalidToken

from apps.api.core.config import settings

log = structlog.get_logger(__name__)

_PREFIX = "enc:v1:"
_LABEL = b"aethermind/stored-token-encryption/v1"


class TokenDecryptError(RuntimeError):
    """A stored token could not be decrypted (key rotated / corrupt)."""


def _fernet() -> Fernet:
    digest = hashlib.sha256(_LABEL + b":" + settings.secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def is_encrypted(stored: str) -> bool:
    return stored.startswith(_PREFIX)


def encrypt_token(plaintext: str) -> str:
    """Encrypt a token for storage; already-encrypted values pass through."""
    if is_encrypted(plaintext):
        return plaintext
    return _PREFIX + _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_token(stored: str) -> str:
    """Recover a token from its stored form.

    Legacy plaintext (no prefix) is returned unchanged. An encrypted
    value that fails to decrypt raises :class:`TokenDecryptError` —
    callers treat that as "no usable connection" and log loudly,
    because it means the encryption key changed under existing rows.
    """
    if not is_encrypted(stored):
        return stored
    try:
        return _fernet().decrypt(stored[len(_PREFIX) :].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise TokenDecryptError(
            "Stored access token could not be decrypted (SECRET_KEY may have rotated)."
        ) from exc


__all__ = ["TokenDecryptError", "decrypt_token", "encrypt_token", "is_encrypted"]
