"""
scribe_core/stt_providers/

Provider-based speech-to-text abstraction shared by both the classic Tk app
and the PySide6 Qt preview.
"""

from .base import (
    AvailabilityResult,
    AvailabilityStatus,
    ChunkResult,
    KEY_PATTERNS,
    ModelSpec,
    ProviderCapabilities,
    STTProvider,
    STTProviderError,
    WordStamp,
    classify_http_status,
    mask_api_keys,
    sanitize_exception_message,
)
from .keystore import (
    LOCAL_FALLBACK_MODEL_ID,
    ProviderKeyStore,
    get_key_store,
    get_providers_dir,
    sanitize_glossary_prompt,
)
from .chunker import (
    encode_audio_in_memory,
    plan_provider_chunks,
    transcribe_with_provider_chunked,
)
from .openai_compat import (
    GroqProvider,
    OpenAICompatibleProvider,
    OpenAIProvider,
)
from .deepgram_provider import DeepgramProvider
from .nvidia_provider import NVIDIA_COLD_START_MESSAGE, NvidiaRivaProvider
from .local_provider import LocalWhisperProvider
from .registry import (
    AvailabilityService,
    STTProviderRegistry,
    get_provider_registry,
    parse_qualified_model_id,
    qualify_model_id,
)
from .vault_zone import (
    PIN_LOCKOUT_SECONDS,
    PIN_MAX_ATTEMPTS,
    ProvidersVaultZone,
    format_preview_key,
    get_event_provider_config,
    validate_pin_format,
)

__all__ = [
    "AvailabilityResult",
    "AvailabilityService",
    "AvailabilityStatus",
    "ChunkResult",
    "DeepgramProvider",
    "GroqProvider",
    "KEY_PATTERNS",
    "LOCAL_FALLBACK_MODEL_ID",
    "LocalWhisperProvider",
    "ModelSpec",
    "NVIDIA_COLD_START_MESSAGE",
    "NvidiaRivaProvider",
    "OpenAICompatibleProvider",
    "OpenAIProvider",
    "PIN_LOCKOUT_SECONDS",
    "PIN_MAX_ATTEMPTS",
    "ProviderCapabilities",
    "ProviderKeyStore",
    "ProvidersVaultZone",
    "STTProvider",
    "STTProviderError",
    "STTProviderRegistry",
    "WordStamp",
    "classify_http_status",
    "encode_audio_in_memory",
    "format_preview_key",
    "get_event_provider_config",
    "get_key_store",
    "get_provider_registry",
    "get_providers_dir",
    "mask_api_keys",
    "parse_qualified_model_id",
    "plan_provider_chunks",
    "qualify_model_id",
    "sanitize_exception_message",
    "sanitize_glossary_prompt",
    "transcribe_with_provider_chunked",
    "validate_pin_format",
]
