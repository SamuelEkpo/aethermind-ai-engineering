"""Dedicated build service — the strongest sandbox deployment option.

Run this as its OWN service (its own Render service / container),
separate from the API:

    uvicorn apps.build_service.main:app --host 0.0.0.0 --port $PORT

Its environment must contain **only**:

- ``BUILD_SERVICE_TOKEN`` — shared bearer token the API presents.
- platform basics (``PORT``, ``PATH``, …).

It must **never** be given ``SECRET_KEY``, ``DATABASE_URL``,
``REDIS_URL``, provider keys, or GitHub tokens: the entire point of
the split is that customer build code executes on a host where the
platform's secrets do not exist — not merely where they are hidden.
Each build is additionally confined with the local sandbox provider
(namespaces + dedicated uid + rlimits; see
apps/api/core/sandbox.py), so the service's own token is not reachable
from build code either (whitelisted env, owner-only /proc entries).

The API selects this service with ``AGENT_BUILD_SANDBOX=service`` and
``AGENT_BUILD_SERVICE_URL`` / ``AGENT_BUILD_SERVICE_TOKEN``. See
docs/sandboxed-builds.md.
"""

from __future__ import annotations

import hmac
import os

import structlog
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from apps.api.core import build_runner
from apps.api.core.sandbox import LocalSandboxProvider

log = structlog.get_logger(__name__)


class BuildRequest(BaseModel):
    files: dict[str, str]
    build_timeout_seconds: int = Field(default=120, ge=10, le=600)
    install_timeout_seconds: int = Field(default=180, ge=10, le=900)


class BuildResponse(BaseModel):
    status: str
    stack: str | None = None
    log_tail: str = ""
    commands: list[str] = []
    sandbox: str | None = None
    isolation: str | None = None


def _expected_token() -> str:
    return os.environ.get("BUILD_SERVICE_TOKEN", "")


def create_app() -> FastAPI:
    app = FastAPI(title="AetherMind Build Service", docs_url=None, redoc_url=None)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/build", response_model=BuildResponse)
    def build(body: BuildRequest, authorization: str = Header(default="")) -> BuildResponse:
        token = _expected_token()
        if not token:
            raise HTTPException(
                status_code=503,
                detail="BUILD_SERVICE_TOKEN is not configured on the build service.",
            )
        presented = authorization.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(presented, token):
            raise HTTPException(status_code=401, detail="Invalid build service token.")
        outcome = build_runner.run_build(
            body.files,
            build_timeout_seconds=body.build_timeout_seconds,
            install_timeout_seconds=body.install_timeout_seconds,
            provider=LocalSandboxProvider(),
        )
        log.info(
            "build_service_build_completed",
            status=outcome.status,
            stack=outcome.stack,
            sandbox=outcome.sandbox,
        )
        return BuildResponse(
            status=outcome.status,
            stack=outcome.stack,
            log_tail=outcome.log_tail,
            commands=outcome.commands,
            sandbox=outcome.sandbox,
            isolation=outcome.isolation,
        )

    return app


app = create_app()


__all__ = ["app", "create_app"]
