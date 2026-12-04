"""TOTP two-factor authentication (RFC 6238), standard library only.

Parameters follow the interoperable defaults authenticator apps
assume: HMAC-SHA-1, 6 digits, 30-second step, 160-bit secret.
Verification accepts the current step plus one step either side for
clock drift (RFC 6238 §5.2) and enforces **replay protection**: a step
that has already been accepted is never accepted again — the caller
persists ``last_step`` from the returned match (NIST SP 800-63B).

Recovery codes are the backup factor: 8 codes of 13 Base32 characters
(65 bits each), shown once at enrolment, stored only as SHA-256
hashes, and burned on use. Verification of login challenges is
rate-limited by the same credential limiter as password login.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

_STEP_SECONDS = 30
_DIGITS = 6
_SECRET_BYTES = 20  # 160 bits -> 32 Base32 characters
_RECOVERY_COUNT = 8
_RECOVERY_CHARS = 13  # 13 * 5 bits = 65 bits per code
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no easily-confused 0/O/1/I/L


def generate_secret() -> str:
    return base64.b32encode(secrets.token_bytes(_SECRET_BYTES)).decode("ascii")


def _hotp(secret_b32: str, counter: int) -> str:
    key = base64.b32decode(secret_b32)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10**_DIGITS)).zfill(_DIGITS)


def current_code(secret_b32: str, *, at: float | None = None) -> str:
    """The code for the current step (used by tests and diagnostics)."""
    step = int((at if at is not None else time.time()) // _STEP_SECONDS)
    return _hotp(secret_b32, step)


def verify_code(
    secret_b32: str, code: str, last_step: int, *, at: float | None = None
) -> int | None:
    """Return the matched time step, or None.

    A match counts only if its step is strictly newer than
    ``last_step`` — replaying an accepted code (or an older one) fails.
    """
    candidate = code.strip().replace(" ", "")
    if len(candidate) != _DIGITS or not candidate.isdigit():
        return None
    step_now = int((at if at is not None else time.time()) // _STEP_SECONDS)
    for step in (step_now - 1, step_now, step_now + 1):
        if step <= last_step:
            continue
        if hmac.compare_digest(_hotp(secret_b32, step), candidate):
            return step
    return None


def otpauth_uri(secret_b32: str, email: str) -> str:
    label = quote(f"AetherMind:{email}", safe="")
    return (
        f"otpauth://totp/{label}?secret={secret_b32}"
        "&issuer=AetherMind&algorithm=SHA1&digits=6&period=30"
    )


def generate_recovery_codes() -> list[str]:
    codes = []
    for _ in range(_RECOVERY_COUNT):
        raw = "".join(secrets.choice(_ALPHABET) for _ in range(_RECOVERY_CHARS))
        codes.append(f"{raw[:5]}-{raw[5:10]}-{raw[10:]}")
    return codes


def hash_recovery_code(code: str) -> str:
    normalised = code.strip().upper().replace("-", "").replace(" ", "")
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


def match_recovery_code(code: str, hashes: tuple[str, ...]) -> str | None:
    """Return the stored hash a presented code matches, or None."""
    digest = hash_recovery_code(code)
    for stored in hashes:
        if hmac.compare_digest(stored, digest):
            return stored
    return None


__all__ = [
    "current_code",
    "generate_recovery_codes",
    "generate_secret",
    "hash_recovery_code",
    "match_recovery_code",
    "otpauth_uri",
    "verify_code",
]
