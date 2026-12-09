"""Model routing across the custom AetherMind model and optional external models.

This package is the Multi-Model Intelligence Layer's gateway (MMIS-001):
``base`` holds the v1 protocol + the normalized error taxonomy,
``gateway`` the provider-neutral v2 contract, ``backends`` / ``openrouter``
/ ``gemini`` / ``groq`` the adapters, and ``router`` the dispatch + fallback
composition point.
"""

from .backends import LocalBackend, OpenAICompatibleBackend
from .base import (
    BackendAuthError,
    BackendCancelledError,
    BackendError,
    BackendKind,
    BackendTimeoutError,
    BackendUnavailableError,
    ErrorKind,
    GenerationBackend,
    MalformedResponseError,
    NoBackendAvailableError,
    ProviderError,
    RateLimitedError,
    RouterError,
    RoutingPolicy,
    UnknownBackendError,
    error_for_http_status,
)
from .gateway import (
    BackendCapabilities,
    CancelToken,
    GenerationChunk,
    GenerationRequest,
    GenerationResult,
    Message,
    StreamingBackend,
    StreamingUnsupportedError,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    backend_capabilities,
    run_request,
)
from .gemini import (
    GEMINI_BASE_URL,
    GEMINI_FREE_TIER_MODELS,
    GEMINI_PROVIDER,
    GeminiBackend,
    gemini_backend,
    register_gemini_models,
)
from .groq import (
    GROQ_BASE_URL,
    GROQ_FREE_PLAN_MODELS,
    GROQ_PROVIDER,
    GroqBackend,
    groq_backend,
    register_groq_models,
)
from .openrouter import (
    OPENROUTER_BASE_URL,
    OPENROUTER_PROVIDER,
    OpenRouterBackend,
    openrouter_backend,
    register_openrouter_models,
)
from .router import ModelRouter

__all__ = [
    "GEMINI_BASE_URL",
    "GEMINI_FREE_TIER_MODELS",
    "GEMINI_PROVIDER",
    "GROQ_BASE_URL",
    "GROQ_FREE_PLAN_MODELS",
    "GROQ_PROVIDER",
    "OPENROUTER_BASE_URL",
    "OPENROUTER_PROVIDER",
    "BackendAuthError",
    "BackendCancelledError",
    "BackendCapabilities",
    "BackendError",
    "BackendKind",
    "BackendTimeoutError",
    "BackendUnavailableError",
    "CancelToken",
    "ErrorKind",
    "GeminiBackend",
    "GenerationBackend",
    "GroqBackend",
    "GenerationChunk",
    "GenerationRequest",
    "GenerationResult",
    "LocalBackend",
    "MalformedResponseError",
    "Message",
    "ModelRouter",
    "NoBackendAvailableError",
    "OpenAICompatibleBackend",
    "OpenRouterBackend",
    "ProviderError",
    "RateLimitedError",
    "RouterError",
    "RoutingPolicy",
    "StreamingBackend",
    "StreamingUnsupportedError",
    "TokenUsage",
    "ToolCall",
    "ToolDefinition",
    "UnknownBackendError",
    "backend_capabilities",
    "error_for_http_status",
    "gemini_backend",
    "groq_backend",
    "openrouter_backend",
    "register_gemini_models",
    "register_groq_models",
    "register_openrouter_models",
    "run_request",
]
