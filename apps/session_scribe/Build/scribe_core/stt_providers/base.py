"""
scribe_core/stt_providers/base.py

Core provider protocol, capability descriptors, standardized availability
classification, word-timestamp data model, and API-key redaction utilities.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from datetime import datetime
import re
import socket
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.error


# ---------------------------------------------------------------------------
# Standardized Real-Time Availability Classes
# ---------------------------------------------------------------------------

class AvailabilityStatus:
    AVAILABLE = "available"
    NEEDS_API_KEY = "needs_api_key"
    INVALID_KEY = "invalid_key"
    NOT_AVAILABLE = "not_available"
    QUOTA_EXCEEDED = "quota_exceeded"
    RATE_LIMITED = "rate_limited"
    OFFLINE = "offline"
    TIMEOUT = "timeout"
    SERVER_ERROR = "server_error"
    RETIRED = "retired"
    NO_WORD_TIMESTAMPS = "no_word_timestamps"
    CONSENT_REQUIRED = "consent_required"

    LABELS: Dict[str, str] = {
        AVAILABLE: "Available",
        NEEDS_API_KEY: "Needs API key",
        INVALID_KEY: "Invalid key (401)",
        NOT_AVAILABLE: "Not available for your account",
        QUOTA_EXCEEDED: "Quota exceeded / billing needed",
        RATE_LIMITED: "Rate limited",
        OFFLINE: "Offline",
        TIMEOUT: "Timeout / cold start",
        SERVER_ERROR: "Server error",
        RETIRED: "Retired",
        NO_WORD_TIMESTAMPS: "No word timestamps",
        CONSENT_REQUIRED: "Audio sharing OFF",
    }

    @classmethod
    def label(cls, status: str) -> str:
        return cls.LABELS.get(status, status)


# ---------------------------------------------------------------------------
# Secret / API Key Redaction (shared across logs, exceptions, reports, tests)
# ---------------------------------------------------------------------------

KEY_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("openai_sk", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{12,}")),
    ("groq_gsk", re.compile(r"\bgsk_[A-Za-z0-9_\-]{12,}")),
    ("nvidia_nvapi", re.compile(r"\bnvapi-[A-Za-z0-9_\-]{10,}")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9_\-]{10,}")),
    ("deepgram_dg", re.compile(r"\bdg_[A-Za-z0-9_\-]{10,}")),
    ("bearer_hdr", re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9_\-\.=]{10,}")),
    ("token_hdr", re.compile(r"(?i)(Token\s+)[A-Za-z0-9_\-\.=]{10,}")),
)


def mask_api_keys(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Redact any known API key patterns or explicit secret strings from text."""
    if not text:
        return ""
    out = str(text)
    for sec in extra_secrets:
        if sec and len(sec) >= 6:
            out = out.replace(sec, "***REDACTED***")
    for name, pat in KEY_PATTERNS:
        if name in ("bearer_hdr", "token_hdr"):
            out = pat.sub(r"\1***REDACTED***", out)
        else:
            out = pat.sub("***REDACTED***", out)
    return out


def sanitize_exception_message(exc: BaseException, extra_secrets: Sequence[str] = ()) -> str:
    return mask_api_keys(str(exc), extra_secrets=extra_secrets)


def now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def mask_last4(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 4:
        return "••••"
    return f"••••{k[-4:]}"


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WordStamp:
    word: str
    start_time: float
    end_time: float
    confidence: Optional[float] = None


@dataclass(frozen=True)
class ProviderCapabilities:
    provider_id: str
    display_name: str
    requires_key: bool
    supports_word_timestamps: bool
    max_request_seconds: Optional[float]
    max_request_bytes: Optional[int]
    accepted_formats: Tuple[str, ...]
    languages: Tuple[str, ...]
    default_chunk_format: str = "flac"  # "flac" | "ogg" | "wav"
    env_var_name: str = ""
    base_url: str = ""
    docs_url: str = ""
    data_retention_url: str = ""
    data_retention_note: str = ""
    keys_console_url: str = ""
    supports_free_probe: bool = True
    is_grpc: bool = False
    is_local: bool = False


@dataclass(frozen=True)
class ModelSpec:
    id: str
    provider: str
    name: str
    supports_word_timestamps: bool = True
    price_per_min_usd: float = 0.0
    max_request_seconds: Optional[float] = 600.0
    max_request_bytes: Optional[int] = 24 * 1024 * 1024
    languages: Tuple[str, ...] = ("en", "en-IN", "multi")
    notes: str = ""
    indian_english_note: str = ""
    speed_factor: float = 10.0
    vram_mb: int = 0
    is_retired: bool = False
    retired_note: str = ""
    is_deprecated: bool = False
    deprecation_note: str = ""
    function_id: str = ""
    endpoint: str = ""
    is_discovered: bool = False

    @property
    def qualified_id(self) -> str:
        if ":" in self.id or self.provider == "local":
            return self.id
        return f"{self.provider}:{self.id}"


@dataclass
class AvailabilityResult:
    provider_id: str
    model_id: str
    status: str
    label: str = ""
    reason: str = ""
    latency_ms: Optional[float] = None
    checked_at: str = field(default_factory=now_hms)
    error_code: Optional[int] = None

    def __post_init__(self) -> None:
        if not self.label:
            base = AvailabilityStatus.label(self.status)
            if self.status == AvailabilityStatus.AVAILABLE and self.latency_ms is not None:
                self.label = f"{base} ({int(round(self.latency_ms))} ms)"
            else:
                self.label = base

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "status": self.status,
            "label": self.label,
            "reason": mask_api_keys(self.reason),
            "latency_ms": self.latency_ms,
            "checked_at": self.checked_at,
            "error_code": self.error_code,
        }


@dataclass
class ChunkResult:
    words: List[WordStamp]
    duration_sec: float
    uploaded_bytes: int
    cost_usd: float
    raw_text: str = ""


class STTProviderError(RuntimeError):
    """Typed error raised by STT providers with redacted message."""

    def __init__(
        self,
        message: str,
        status_class: str = AvailabilityStatus.SERVER_ERROR,
        http_status: Optional[int] = None,
        retryable: bool = False,
        extra_secrets: Sequence[str] = (),
    ) -> None:
        safe = mask_api_keys(message, extra_secrets=extra_secrets)
        super().__init__(safe)
        self.status_class = status_class
        self.http_status = http_status
        self.retryable = retryable


# ---------------------------------------------------------------------------
# HTTP / Network Error Classification
# ---------------------------------------------------------------------------

def classify_http_status(http_status: Optional[int], body_text: str = "") -> Tuple[str, bool, str]:
    """
    Map an HTTP status code + error body to (AvailabilityStatus, retryable, user_reason).
    """
    low = (body_text or "").lower()
    if http_status == 401:
        return (
            AvailabilityStatus.INVALID_KEY,
            False,
            "API key was rejected (HTTP 401). Check or replace the key in Providers & Keys.",
        )
    if http_status == 402 or "insufficient_quota" in low or "billing" in low or "credit" in low:
        return (
            AvailabilityStatus.QUOTA_EXCEEDED,
            False,
            "Quota exceeded or billing setup required for this account.",
        )
    if http_status == 403:
        return (
            AvailabilityStatus.NOT_AVAILABLE,
            False,
            "Access denied for your account (HTTP 403). Check project permissions or billing.",
        )
    if http_status == 404 or "function_not_found" in low or "not found for account" in low or "model_not_found" in low:
        return (
            AvailabilityStatus.NOT_AVAILABLE,
            False,
            "This model is not available for your account (HTTP 404 / retired).",
        )
    if http_status == 429:
        if "quota" in low or "billing" in low or "exceeded your current quota" in low:
            return (
                AvailabilityStatus.QUOTA_EXCEEDED,
                False,
                "Quota exceeded or billing setup required (HTTP 429).",
            )
        return (
            AvailabilityStatus.RATE_LIMITED,
            True,
            "Rate limit reached (HTTP 429). Retrying with backoff.",
        )
    if http_status is not None and 500 <= http_status < 600:
        return (
            AvailabilityStatus.SERVER_ERROR,
            True,
            f"Provider server error (HTTP {http_status}).",
        )
    return (
        AvailabilityStatus.SERVER_ERROR,
        False,
        mask_api_keys(f"Request failed (HTTP {http_status})." if http_status else body_text or "Unknown error."),
    )


def classify_network_exception(exc: BaseException, extra_secrets: Sequence[str] = ()) -> Tuple[str, bool, str]:
    """Classify urllib / socket / timeout errors into standardized status classes."""
    if isinstance(exc, urllib.error.HTTPError):
        body = ""
        try:
            raw = exc.read()
            if raw:
                body = raw.decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        cls, ret, msg = classify_http_status(exc.code, body)
        return cls, ret, mask_api_keys(msg, extra_secrets=extra_secrets)

    if isinstance(exc, (TimeoutError, socket.timeout)):
        return AvailabilityStatus.TIMEOUT, True, "Connection timed out (cold start or slow network)."

    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return AvailabilityStatus.TIMEOUT, True, "Connection timed out."
        r_str = str(reason).lower()
        if "timed out" in r_str or "timeout" in r_str:
            return AvailabilityStatus.TIMEOUT, True, "Connection timed out."
        if any(tok in r_str for tok in ("getaddrinfo", "name or service", "network is unreachable", "refused", "errno 11001", "offline")):
            return AvailabilityStatus.OFFLINE, True, "Cannot reach provider (offline or DNS/firewall blocked)."
        return AvailabilityStatus.OFFLINE, True, mask_api_keys(f"Network error: {reason}", extra_secrets=extra_secrets)

    low = str(exc).lower()
    if "timed out" in low or "deadline_exceeded" in low or "failed to establish link to worker" in low:
        return AvailabilityStatus.TIMEOUT, True, "Request timed out (cold start or slow worker)."
    if "getaddrinfo" in low or "unreachable" in low or "connection refused" in low:
        return AvailabilityStatus.OFFLINE, True, "Cannot reach provider (offline or blocked)."
    return AvailabilityStatus.SERVER_ERROR, False, sanitize_exception_message(exc, extra_secrets=extra_secrets)


# ---------------------------------------------------------------------------
# Abstract Provider Interface
# ---------------------------------------------------------------------------

class STTProvider(abc.ABC):
    """Unified interface for every speech-to-text provider (cloud or local)."""

    @property
    @abc.abstractmethod
    def capabilities(self) -> ProviderCapabilities:
        """Return static capability and privacy metadata for this provider."""

    @abc.abstractmethod
    def static_models(self) -> List[ModelSpec]:
        """Return built-in model catalog entries (including retired/deprecated notes)."""

    def list_models(self, api_key: str, timeout: float = 15.0) -> List[ModelSpec]:
        """Discover models available to *api_key* (free endpoint, no audio uploaded)."""
        return [m for m in self.static_models() if not m.is_retired]

    @abc.abstractmethod
    def check_availability(
        self,
        api_key: str,
        model_id: Optional[str] = None,
        deep: bool = False,
        timeout: float = 15.0,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> AvailabilityResult:
        """Probe provider/model health. Use free endpoints first; deep=True only on demand."""

    @abc.abstractmethod
    def transcribe_chunk(
        self,
        audio_bytes: bytes,
        audio_format: str,
        model_id: str,
        api_key: str,
        language: str = "en",
        glossary_terms: Optional[List[str]] = None,
        timeout: float = 120.0,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> ChunkResult:
        """Transcribe one encoded audio chunk and return word-level timestamps."""
