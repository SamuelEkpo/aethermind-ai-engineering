"""Voice Engineering service (Rev 2.0 Capability 11 backlog item).

Voice input for engineering tasks: speech is transcribed by a
pluggable provider and the transcript becomes a task description
that enters the existing controlled lifecycle (plan → approve →
execute → verify). Voice never bypasses an approval — a spoken
command produces a task exactly like a typed one, and nothing runs
until the plan is approved.

Provider model: transcription runs on Google Gemini
(``generateContent`` with inline audio), selected when
``GEMINI_API_KEY`` is configured in the deployment environment —
the same key the Gemini generation adapter uses. Samuel removed
the previous Groq/Whisper provider on 2026-12-10 ("Remove the
groq, so we can produce"): its key could never be configured, so
voice stayed gated. Without a configured provider the voice
surface reports itself honestly as unavailable
(``voice_not_configured``) — the endpoints, upload validation and
task bridge are live, transcription is the one gated piece.
Additional providers plug in by implementing
:class:`TranscriptionProvider` and registering in
:func:`provider_from_settings`.

Audio formats: Gemini accepts wav/mp3/aiff/aac/ogg/flac inline.
Browser MediaRecorder produces webm/opus (Chrome) or mp4/aac
(Safari), which Gemini does not accept, so those containers are
transcoded to 16 kHz mono WAV server-side with ffmpeg when it is
available in the image; without ffmpeg they are refused with a
clear ``audio_type_not_supported`` error rather than sent to fail.
"""

from __future__ import annotations

import base64
import shutil
import subprocess
from typing import Any, Protocol

import httpx
import structlog

log = structlog.get_logger(__name__)

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
# Model fallback chain: Google retires/renames Flash models (the 2.x
# names 404 for new keys) and the free tier 503s under load, so walk
# the chain on 404/429/5xx/timeout and cache whichever model answers.
GEMINI_TRANSCRIPTION_MODELS: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-flash-latest",
    "gemini-3.7-flash",
    # Proven fast on this deployment's key while 3.8-flash queues
    # (config.py, 2026-12-09); last-resort when the chain above is
    # saturated (429/503 across all three observed 2026-12-10).
    "gemini-3.5-flash-lite",
)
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
    "audio/aac",
    "audio/flac",
    "audio/aiff",
    "audio/x-aiff",
}
# Upload content type -> Gemini inline_data mime type, for formats
# Gemini accepts as-is.
_GEMINI_MIME_TYPES = {
    "audio/wav": "audio/wav",
    "audio/x-wav": "audio/wav",
    "audio/mpeg": "audio/mp3",
    "audio/mp3": "audio/mp3",
    "audio/ogg": "audio/ogg",
    "audio/flac": "audio/flac",
    "audio/aac": "audio/aac",
    "audio/aiff": "audio/aiff",
    "audio/x-aiff": "audio/aiff",
}
# Containers Gemini rejects; transcoded to WAV with ffmpeg.
_TRANSCODE_CONTENT_TYPES = {"audio/webm", "audio/mp4", "audio/m4a", "audio/x-m4a"}

_TRANSCRIPTION_PROMPT = (
    "Transcribe this audio exactly as spoken. Return only the "
    "transcript text, with no commentary, labels, or timestamps. "
    "If there is no intelligible speech, return an empty response."
)

_gemini_working_model: str | None = None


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


def _transcode_to_wav(audio: bytes) -> bytes:
    """Transcode a browser recording container to 16 kHz mono WAV."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise VoiceError(
            "audio_type_not_supported",
            "This recording format (webm/mp4) needs server-side "
            "transcoding, which is not available on this deployment. "
            "Upload wav, mp3, ogg, flac, or aac audio instead.",
            status_code=415,
        )
    try:
        proc = subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-i",
                "pipe:0",
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "wav",
                "pipe:1",
            ],
            input=audio,
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VoiceError(
            "transcription_failed",
            f"Audio transcoding failed: {exc.__class__.__name__}",
            status_code=502,
        ) from exc
    if proc.returncode != 0 or not proc.stdout:
        raise VoiceError(
            "audio_type_not_supported",
            "The uploaded audio could not be decoded. Upload wav, mp3, "
            "ogg, flac, or aac audio instead.",
            status_code=415,
        )
    return proc.stdout


def _gemini_audio(audio: bytes, content_type: str) -> tuple[bytes, str]:
    """Return (audio bytes, Gemini mime type) for one upload."""
    mime = _GEMINI_MIME_TYPES.get(content_type)
    if mime is not None:
        return audio, mime
    if content_type in _TRANSCODE_CONTENT_TYPES:
        return _transcode_to_wav(audio), "audio/wav"
    raise VoiceError(
        "audio_type_not_supported",
        f"Content type {content_type!r} is not a supported audio type.",
        status_code=415,
    )


class GeminiTranscriptionProvider:
    """Gemini audio transcription (generateContent, inline audio)."""

    name = "gemini"
    model = GEMINI_TRANSCRIPTION_MODELS[0]

    def __init__(self, api_key: str, *, timeout: float = 50.0) -> None:
        self._api_key = api_key
        self._timeout = timeout

    def transcribe(self, audio: bytes, *, content_type: str, filename: str) -> dict[str, Any]:
        audio_bytes, mime_type = _gemini_audio(audio, content_type)
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": _TRANSCRIPTION_PROMPT},
                        {
                            "inline_data": {
                                "mime_type": mime_type,
                                "data": base64.b64encode(audio_bytes).decode("ascii"),
                            }
                        },
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": 2048,
                # Transcription needs speed, not deep reasoning: low
                # thinking avoids free-tier queue timeouts.
                "thinkingConfig": {"thinkingLevel": "low"},
            },
        }
        candidates = list(GEMINI_TRANSCRIPTION_MODELS)
        if _gemini_working_model in candidates:
            candidates.remove(_gemini_working_model)
            candidates.insert(0, _gemini_working_model)
        attempts: list[str] = []
        with httpx.Client(timeout=self._timeout) as client:
            for model in candidates:
                try:
                    response = client.post(
                        f"{GEMINI_BASE_URL}/models/{model}:generateContent",
                        headers={
                            "x-goog-api-key": self._api_key,
                            "Content-Type": "application/json",
                        },
                        json=payload,
                    )
                except httpx.TransportError as exc:
                    attempts.append(f"{model}: {exc.__class__.__name__}")
                    continue
                if response.status_code == 200:
                    text = _response_text(response)
                    if not text:
                        raise VoiceError(
                            "transcription_empty",
                            "The transcription came back empty — no speech "
                            "was recognised.",
                        )
                    globals()["_gemini_working_model"] = model
                    return {"text": text, "provider": self.name, "model": model}
                attempts.append(f"{model}: HTTP {response.status_code}")
                # 404 = retired name; 429/5xx = capacity. Either way the
                # next model may answer. Auth/config errors (400/401/403)
                # would fail identically, so stop.
                if response.status_code not in (404, 429, 500, 502, 503):
                    break
        raise VoiceError(
            "transcription_failed",
            "Transcription provider failed (" + " | ".join(attempts) + ").",
            status_code=502,
        )


def _response_text(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError as exc:
        raise VoiceError(
            "transcription_failed",
            "Transcription provider returned invalid JSON.",
            status_code=502,
        ) from exc
    candidates = data.get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(
        part.get("text", "") for part in parts if isinstance(part, dict)
    ).strip()


def provider_from_settings(settings: Any) -> TranscriptionProvider | None:
    """The configured transcription provider, or None.

    Env-gated by design: GEMINI_API_KEY present → Gemini audio
    transcription (same key as the Gemini generation adapter).
    Nothing configured → voice reports unavailable, honestly.
    """
    api_key = getattr(settings, "gemini_api_key", None)
    if api_key:
        return GeminiTranscriptionProvider(str(api_key))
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
