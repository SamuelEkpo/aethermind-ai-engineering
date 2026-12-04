"""Admin operations that do not fit the customer surface.

Currently one operation: issuing password-reset tokens. There is no
email provider configured, so resets cannot be emailed; instead an
admin (an env-configured API key whose tier is ``admin``) mints a
one-time token here and hands it to the customer out-of-band. Only the
token's SHA-256 hash is stored. See docs/customer-accounts.md.

This router lives under ``/v1/admin`` so the API-key middleware guards
it like every other non-auth ``/v1`` route; the handler additionally
requires the caller's key to be mapped to the admin tier.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from apps.api.core import auth, quota
from apps.api.core.config import settings
from apps.api.core.security import hash_api_key

router = APIRouter(prefix="/v1/admin", tags=["admin"])
log = structlog.get_logger(__name__)


class ResetTokenRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)


class ResetTokenResponse(BaseModel):
    email: str
    reset_token: str  # shown ONCE to the admin; only its hash is stored
    expires_at: str


@router.post("/password-reset-token", response_model=ResetTokenResponse)
def issue_reset_token(request: Request, body: ResetTokenRequest) -> ResetTokenResponse:
    # The API-key middleware has authenticated the caller; the caller's
    # key must additionally be an admin-tier key (env mapping or a
    # user key whose account tier is admin).
    status = quota.quota_status(request)
    if status.tier != "admin":
        raise HTTPException(status_code=403, detail="Admin tier required.")
    email = auth.validate_email(body.email)
    store = auth.get_user_store(request)
    user = store.get_user_by_email(email)
    if user is None or not user.is_active:
        raise HTTPException(status_code=404, detail="No active account for that email.")
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(UTC) + timedelta(minutes=settings.password_reset_token_expire_minutes)
    store.save_reset_token(hash_api_key(token), user.id, expires_at.isoformat())
    log.info("password_reset_token_issued", user_id=user.id)
    return ResetTokenResponse(email=email, reset_token=token, expires_at=expires_at.isoformat())


__all__ = ["router"]
