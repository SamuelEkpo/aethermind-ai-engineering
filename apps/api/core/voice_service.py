"""Voice Engineering service (Rev 2.0 Capability 11 backlog item).

Voice input for engineering tasks: speech is transcribed by a
pluggable provider and the transcript becomes a task description
that enters the existing controlled lifecycle (plan → approve →
execute → verify). Voice never bypasses an approval — a spoken
command produces a task exactly like a typed one, and nothing runs
until the plan is approved.

Provider model: the platform ships a Groq transcription provider
(Whisper, OpenAI-compatible audio API) selected when
``GROQ_API_KEY`` is configured in the deployment environment.
Without a configured provider the voice surface reports itself
honestly as unavailable (``voice_not_configured``) — the endpoints,
upload validation and task bridge are live, transcription is the
one gated piece. Additional providers plug in by implementing
:class:`TranscriptionProvider` and registering in
:func:`provider_from_settings`.
"""

from __future__ import annotations

from typing import Any, Protocol

import httpx
import structlog

log = structlog.get_logger(__name__)

GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_TRANSCRIPTION_MODEL = "whisper-large-v3-turbo"
MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MB upload cap
ALLOWED_CONTENT_TYPES = {
    "audio/webm",
    "audio/ogg",
    "audio/mpeg",
    "audio/mp3",
    "audio/wav",
    "audio/x-wav",
    "audio/mp4",
    "audio/m4a",
    "audio/x-m4a",
    "audio/flac",
}


class VoiceError(Exception):
    """A voice-domain refusal with a stable machine-readable code."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class TranscriptionProvider(Protocol):
    name: str
    model: str

    def transcribe(self, audio: bytes, *, content_type: str, filename: str) -> dict[str, Any]:
        """Return {"text": str, ...} for the audio, or raise VoiceError."""
        ...


class GroqTranscriptionProvider:
    """Groq Whisper transcription (OpenAI-compatible audio API)."""

    name = "groq"
    model = GROQ_TRANSCRIPTION_MODEL

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def transcribe(self, audio: bytes, *, content_type: str, filename: str) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=120.0) as client:
                response = client.post(
                    GROQ_TRANSCRIPTION_URL,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    files={"file": (filename, audio, content_type)},
                    data={"model": self.model, "response_format": "json"},
                )
        except Exception as exc:  # noqa: BLE001 - provider failure is a domain error
            raise VoiceError(
                "transcription_failed",
                f"Transcription provider unreachable: {exc.__class__.__name__}",
                status_code=502,
            ) from exc
        if response.status_code != 200:
            raise VoiceError(
                "transcription_failed",
                f"Transcription provider responded HTTP {response.status_code}.",
                status_code=502,
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise VoiceError(
                "transcription_failed",
                "Transcription provider returned invalid JSON.",
                status_code=502,
            ) from exc
        text = str(payload.get("text") or "").strip()
        if not text:
            raise VoiceError(
                "transcription_empty",
                "The transcription came back empty — no speech was recognised.",
            )
        return {"text": text, "provider": self.name, "model": self.model}


def provider_from_settings(settings: Any) -> TranscriptionProvider | None:
    """The configured transcription provider, or None.

    Env-gated by design: GROQ_API_KEY present → Groq/Whisper.
    Nothing configured → voice reports unavailable, honestly.
    """
    api_key = getattr(settings, "groq_api_key", None)
    if api_key:
        return GroqTranscriptionProvider(str(api_key))
    return None


def voice_status(settings: Any) -> dict[str, Any]:
    provider = provider_from_settings(settings)
    if provider is None:
        return {
            "available": False,
            "provider": None,
            "model": None,
            "reason": "no_transcription_provider_configured",
            "detail": (
                "Voice transcription is not configured on this deployment "
                "(no transcription provider key). The voice surface is "
                "built; it activates when a provider key is configured."
            ),
        }
    return {
        "available": True,
        "provider": provider.name,
        "model": provider.model,
        "reason": None,
        "detail": "Voice transcription is configured.",
    }


def validate_audio(audio: bytes, content_type: str | None) -> str:
    """Validate an upload; return the normalised content type."""
    if not audio:
        raise VoiceError("audio_empty", "The uploaded audio is empty.")
    if len(audio) > MAX_AUDIO_BYTES:
        raise VoiceError(
            "audio_too_large",
            f"Audio exceeds the {MAX_AUDIO_BYTES // (1024 * 1024)} MB limit.",
            status_code=413,
        )
    normalised = (content_type or "").split(";")[0].strip().lower()
    if normalised not in ALLOWED_CONTENT_TYPES:
        raise VoiceError(
            "audio_type_not_supported",
            f"Content type {content_type!r} is not a supported audio type.",
            status_code=415,
        )
    return normalised


def transcribe_audio(
    settings: Any, audio: bytes, *, content_type: str | None, filename: str
) -> dict[str, Any]:
    """Validate + transcribe one upload through the configured provider."""
    provider = provider_from_settings(settings)
    if provider is None:
        raise VoiceError(
            "voice_not_configured",
            "Voice transcription is not configured on this deployment yet.",
            status_code=503,
        )
    normalised = validate_audio(audio, content_type)
    result = provider.transcribe(audio, content_type=normalised, filename=filename)
    log.info(
        "voice_transcribed",
        provider=result.get("provider"),
        model=result.get("model"),
        chars=len(result.get("text") or ""),
    )
    return result
