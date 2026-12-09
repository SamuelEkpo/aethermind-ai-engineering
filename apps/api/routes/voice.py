"""Voice Engineering API (voice input for engineering tasks).

Speech → transcription → a task in the existing controlled
lifecycle. Two surfaces:

- ``POST /v1/voice/transcribe``: audio upload → transcript text.
  The workspace fills the task description with the transcript so
  the user reviews/edits it before anything is created.
- ``POST /v1/voice/tasks``: audio upload + session/repository →
  transcript → a real task (planning scheduled), returned with the
  transcript so the user sees exactly what was heard.

Transcription is provider-pluggable and env-gated (see
``apps/api/core/voice_service.py``): without a configured provider
key the endpoints answer 503 ``voice_not_configured`` and
``GET /v1/voice/status`` says so plainly. Nothing about voice
bypasses approvals: a voice-created task is a task, with the same
plan → approve → execute → verify lifecycle as a typed one.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse

from apps.api.core import voice_service
from apps.api.core.config import settings
from apps.api.core.voice_service import VoiceError
from apps.api.routes import task_common as tc
from apps.api.routes.tasks import _schedule_planning

router = APIRouter(tags=["voice"])
log = structlog.get_logger(__name__)


def _owner_and_store(request: Request) -> tuple[Any, Any, JSONResponse | None]:
    owner = tc.resolve_owner(request)
    if isinstance(owner, JSONResponse):
        return None, None, owner
    store = tc.require_task_store(request)
    if isinstance(store, JSONResponse):
        return None, None, store
    return owner, store, None


@router.get("/v1/voice/status")
async def voice_status(request: Request) -> Any:
    owner, _store, err = _owner_and_store(request)
    if err is not None:
        return err
    return voice_service.voice_status(settings)


@router.post("/v1/voice/transcribe")
async def transcribe(request: Request, file: Annotated[UploadFile, File()]) -> Any:
    owner, _store, err = _owner_and_store(request)
    if err is not None:
        return err
    audio = await file.read()
    try:
        result = await asyncio.to_thread(
            voice_service.transcribe_audio,
            settings,
            audio,
            content_type=file.content_type,
            filename=file.filename or "audio.webm",
        )
    except VoiceError as exc:
        return tc.error(exc.status_code, exc.code, exc.message)
    return result


@router.post("/v1/voice/tasks", status_code=201)
async def create_voice_task(
    request: Request,
    file: Annotated[UploadFile, File()],
    session_id: Annotated[str, Form()],
    repository_id: Annotated[str, Form()],
    kind: Annotated[str, Form()] = "feature",
) -> Any:
    owner, store, err = _owner_and_store(request)
    if err is not None:
        return err
    if kind not in ("feature", "debug"):
        return tc.error(422, "invalid_kind", "Task kind must be 'feature' or 'debug'.")
    session = store.get_session(owner.id, session_id)
    if session is None:
        return tc.error(404, "session_not_found", "Session not found.")
    link = store.get_link(owner.id, repository_id)
    if link is None or link.project_id != session.project_id:
        return tc.error(
            404, "repository_not_found", "Repository link not found for this session's project."
        )
    repo = tc.resolve_repo_for_link(request, store, link)
    if isinstance(repo, JSONResponse):
        return repo
    audio = await file.read()
    try:
        result = await asyncio.to_thread(
            voice_service.transcribe_audio,
            settings,
            audio,
            content_type=file.content_type,
            filename=file.filename or "audio.webm",
        )
    except VoiceError as exc:
        return tc.error(exc.status_code, exc.code, exc.message)
    now = tc.now_iso()
    task = store.create_task(
        {
            "id": str(uuid.uuid4()),
            "session_id": session.id,
            "project_id": session.project_id,
            "repository_id": link.id,
            "owner_user_id": owner.id,
            "description": result["text"][:4000],
            "kind": kind,
            "status": "created",
            "current_plan_id": None,
            "failure_reason": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    store.append_event(
        owner_user_id=owner.id,
        project_id=session.project_id,
        session_id=session.id,
        task_id=task.id,
        plan_id=None,
        approval_id=None,
        event_type="task.created_from_voice",
        actor="owner",
        payload={
            "provider": result.get("provider"),
            "model": result.get("model"),
            "transcript_chars": len(result["text"]),
        },
    )
    _schedule_planning(request, store=store, task=task, repo=repo)
    return {
        "task": {
            "id": task.id,
            "status": task.status,
            "kind": task.kind,
            "description": task.description,
            "project_id": task.project_id,
        },
        "transcript": result["text"],
        "provider": result.get("provider"),
        "model": result.get("model"),
    }
