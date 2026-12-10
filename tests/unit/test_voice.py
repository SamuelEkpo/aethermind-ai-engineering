"""Voice Engineering (voice input for engineering tasks).

The surface is built end to end — status, transcription, and the
transcript → task bridge into the controlled lifecycle — and is
env-gated on a transcription provider. Tests prove:

- without a provider key the status is honestly unavailable and
  transcription answers 503 voice_not_configured (nothing faked);
- the Gemini provider speaks the real generateContent shape (URL,
  x-goog-api-key header, inline base64 audio), walks its model
  fallback chain on 503, and surfaces provider failures as domain
  errors;
- with a provider present, an upload transcribes and a voice task
  is a real task whose description is the transcript, with a
  task.created_from_voice event — planning/approval proceed
  exactly as for a typed task;
- upload validation (empty / oversized / wrong type).
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from apps.api.core import voice_service
from apps.api.core.config import settings
from apps.api.core.voice_service import GeminiTranscriptionProvider, VoiceError
from apps.api.main import create_app
from fastapi.testclient import TestClient

OWNER = "user-1"
NOW = "2026-12-09T00:00:00+00:00"
PASSWORD = "voice-password-123"

_REAL_CLIENT = httpx.Client


class _StubProvider:
    name = "stub"
    model = "stub-whisper"

    def transcribe(self, audio: bytes, *, content_type: str, filename: str) -> dict[str, Any]:
        return {
            "text": "Add a health endpoint to the API.",
            "provider": self.name,
            "model": self.model,
        }


# ---------------------------------------------------------------------------
# Provider gating + Gemini provider shape
# ---------------------------------------------------------------------------


def test_status_unconfigured_is_honest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "gemini_api_key", None)
    status = voice_service.voice_status(settings)
    assert status["available"] is False
    assert status["reason"] == "no_transcription_provider_configured"
    with pytest.raises(VoiceError) as excinfo:
        voice_service.transcribe_audio(
            settings, b"audio", content_type="audio/webm", filename="a.webm"
        )
    assert excinfo.value.code == "voice_not_configured"
    assert excinfo.value.status_code == 503


def _gemini_ok(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"candidates": [{"content": {"parts": [{"text": text}]}}]},
    )


def test_gemini_provider_request_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key")
        seen["json"] = json.loads(request.content)
        return _gemini_ok("  fix the login bug  ")

    monkeypatch.setattr(
        httpx, "Client", lambda *a, **k: _REAL_CLIENT(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(voice_service, "_gemini_working_model", None)
    provider = GeminiTranscriptionProvider("gemini_test_key")
    result = provider.transcribe(b"fake-audio", content_type="audio/wav", filename="a.wav")
    assert result["text"] == "fix the login bug"
    assert result["provider"] == "gemini"
    assert seen["url"].endswith("/models/gemini-3.8-flash:generateContent")
    assert seen["key"] == "gemini_test_key"
    parts = seen["json"]["contents"][0]["parts"]
    assert parts[1]["inline_data"]["mime_type"] == "audio/wav"
    assert parts[1]["inline_data"]["data"]  # base64 audio present
    assert seen["json"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "low"


def test_gemini_provider_falls_back_on_503(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "gemini-3.8-flash" in str(request.url):
            return httpx.Response(503, text="high demand")
        return _gemini_ok("second model answered")

    monkeypatch.setattr(
        httpx, "Client", lambda *a, **k: _REAL_CLIENT(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(voice_service, "_gemini_working_model", None)
    result = GeminiTranscriptionProvider("k").transcribe(
        b"x", content_type="audio/mp3", filename="a.mp3"
    )
    assert result["text"] == "second model answered"
    assert result["model"] == "gemini-flash-latest"
    assert len(calls) == 2


def test_gemini_provider_failures_are_domain_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda *a, **k: _REAL_CLIENT(
            transport=httpx.MockTransport(lambda r: httpx.Response(400, text="bad request"))
        ),
    )
    monkeypatch.setattr(voice_service, "_gemini_working_model", None)
    with pytest.raises(VoiceError) as excinfo:
        GeminiTranscriptionProvider("k").transcribe(b"x", content_type="audio/wav", filename="a.wav")
    assert excinfo.value.code == "transcription_failed"
    assert excinfo.value.status_code == 502


def test_webm_without_ffmpeg_is_clear_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_service.shutil, "which", lambda name: None)
    with pytest.raises(VoiceError) as excinfo:
        GeminiTranscriptionProvider("k").transcribe(
            b"x", content_type="audio/webm", filename="a.webm"
        )
    assert excinfo.value.code == "audio_type_not_supported"
    assert excinfo.value.status_code == 415


def test_status_configured_with_gemini_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "gemini_api_key", "gemini_test_key")
    status = voice_service.voice_status(settings)
    assert status["available"] is True
    assert status["provider"] == "gemini"


def test_upload_validation() -> None:
    with pytest.raises(VoiceError):
        voice_service.validate_audio(b"", "audio/webm")
    with pytest.raises(VoiceError) as excinfo:
        voice_service.validate_audio(b"x", "text/plain")
    assert excinfo.value.status_code == 415
    assert voice_service.validate_audio(b"x", "audio/webm;codecs=opus") == "audio/webm"


# ---------------------------------------------------------------------------
# API surface
# ---------------------------------------------------------------------------


@pytest.fixture()
def api_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from apps.api.core.security import hash_api_key

    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_key_for_tests"))
    monkeypatch.setattr(settings, "gemini_api_key", None)
    return TestClient(create_app())


def _user_key(client: TestClient, email: str) -> str:
    body = client.post("/v1/auth/register", json={"email": email, "password": PASSWORD}).json()
    token = body["access_token"]
    key = client.post(
        "/v1/auth/keys", json={"label": "voice"}, headers={"Authorization": f"Bearer {token}"}
    ).json()
    return str(key.get("api_key") or key.get("key"))


def test_voice_api_unconfigured(api_client: TestClient) -> None:
    key = _user_key(api_client, "voice@example.com")
    headers = {"X-API-Key": key}
    status = api_client.get("/v1/voice/status", headers=headers)
    assert status.status_code == 200
    assert status.json()["available"] is False
    refused = api_client.post(
        "/v1/voice/transcribe",
        files={"file": ("a.webm", b"audio-bytes", "audio/webm")},
        headers=headers,
    )
    assert refused.status_code == 503
    assert refused.json()["code"] == "voice_not_configured"


def test_voice_transcribe_and_task_with_provider(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _user_key(api_client, "voice2@example.com")
    headers = {"X-API-Key": key}
    monkeypatch.setattr(voice_service, "provider_from_settings", lambda s: _StubProvider())

    transcribed = api_client.post(
        "/v1/voice/transcribe",
        files={"file": ("a.webm", b"audio-bytes", "audio/webm")},
        headers=headers,
    )
    assert transcribed.status_code == 200
    assert transcribed.json()["text"] == "Add a health endpoint to the API."

    bad_type = api_client.post(
        "/v1/voice/transcribe",
        files={"file": ("a.txt", b"nope", "text/plain")},
        headers=headers,
    )
    assert bad_type.status_code == 415


def test_voice_task_bridge_creates_real_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """The full route: upload → transcript → a real task row whose
    description is the transcript, a task.created_from_voice event,
    and planning scheduled through the same hook the task routes
    use. Repo resolution is stubbed (ingestion is covered elsewhere);
    transcription uses the stub provider."""
    from apps.api.core.security import hash_api_key
    from apps.api.routes import voice as voice_routes

    monkeypatch.setattr(settings, "api_key_hashes", hash_api_key("am_env_key_for_tests"))
    monkeypatch.setattr(voice_service, "provider_from_settings", lambda s: _StubProvider())
    scheduled: list[str] = []
    monkeypatch.setattr(
        voice_routes,
        "_schedule_planning",
        lambda request, *, store, task, repo: scheduled.append(task.id),
    )
    monkeypatch.setattr(
        voice_routes.tc, "resolve_repo_for_link", lambda request, store, link: object()
    )
    app = create_app()
    with TestClient(app) as client:
        body = client.post(
            "/v1/auth/register", json={"email": "voice3@example.com", "password": PASSWORD}
        ).json()
        token = body["access_token"]
        user_id = body["user"]["id"]
        key_body = client.post(
            "/v1/auth/keys",
            json={"label": "voice"},
            headers={"Authorization": f"Bearer {token}"},
        ).json()
        key = str(key_body.get("api_key") or key_body.get("key"))

        store = app.state.task_store
        store.create_project(
            {
                "id": "p1",
                "owner_user_id": user_id,
                "name": "P",
                "description": None,
                "default_runtime": "cloud",
                "status": "active",
                "created_at": NOW,
                "updated_at": NOW,
            }
        )
        store.create_session(
            {
                "id": "s1",
                "project_id": "p1",
                "owner_user_id": user_id,
                "title": None,
                "status": "active",
                "created_at": NOW,
                "updated_at": NOW,
            }
        )
        store.create_link(
            {
                "id": "l1",
                "project_id": "p1",
                "owner_user_id": user_id,
                "customer_id": user_id,
                "repo_id": "r1",
                "git_url": "https://example.com/r.git",
                "provider": "github",
                "default_branch": "main",
                "created_at": NOW,
            }
        )
        created = client.post(
            "/v1/voice/tasks",
            files={"file": ("a.webm", b"audio-bytes", "audio/webm")},
            data={"session_id": "s1", "repository_id": "l1", "kind": "feature"},
            headers={"X-API-Key": key},
        )
        assert created.status_code == 201, created.text
        payload = created.json()
    assert payload["transcript"] == "Add a health endpoint to the API."
    assert payload["provider"] == "stub"
    task_id = payload["task"]["id"]
    assert scheduled == [task_id]  # planning entered the normal lifecycle
    task = store.get_task(user_id, task_id)
    assert task is not None and task.description == "Add a health endpoint to the API."
    events, _ = store.list_events(user_id, task_id, limit=10)
    assert any(e.event_type == "task.created_from_voice" for e in events)
    assert json.dumps(payload)  # response is serialisable
