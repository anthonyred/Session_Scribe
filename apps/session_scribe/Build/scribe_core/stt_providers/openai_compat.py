"""
scribe_core/stt_providers/openai_compat.py

One OpenAI-compatible HTTPS client serving both OpenAI and Groq (and any
OpenAI-compatible transcription service) using stdlib urllib (zero extra deps).
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request
import uuid

from .base import (
    AvailabilityResult,
    AvailabilityStatus,
    ChunkResult,
    ModelSpec,
    ProviderCapabilities,
    STTProvider,
    STTProviderError,
    WordStamp,
    classify_network_exception,
    mask_api_keys,
)
from .keystore import sanitize_glossary_prompt


def _build_multipart_body(
    fields: List[Tuple[str, str]],
    file_field: str,
    filename: str,
    content_type: str,
    file_bytes: bytes,
) -> Tuple[bytes, str]:
    boundary = f"----SessionScribe{uuid.uuid4().hex}"
    parts: List[bytes] = []
    for k, v in fields:
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        )
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


_AUDIO_MIME = {
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
}

_AUDIO_KEYWORDS = ("whisper", "transcribe", "asr", "audio")


def _urlopen_default(req: urllib.request.Request, timeout: float = 30.0) -> Tuple[int, bytes]:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(getattr(resp, "status", 200)), resp.read()


class OpenAICompatibleProvider(STTProvider):
    """Reusable HTTPS client for OpenAI-compatible /models and /audio/transcriptions."""

    def __init__(
        self,
        caps: ProviderCapabilities,
        models: List[ModelSpec],
        http_opener: Optional[Callable[[urllib.request.Request, float], Tuple[int, bytes]]] = None,
        base_url_override: Optional[str] = None,
    ) -> None:
        self._caps = caps
        self._models = models
        self._http_opener = http_opener or _urlopen_default
        self._base_url_override = (base_url_override or "").rstrip("/")

    @property
    def base_url(self) -> str:
        return (self._base_url_override or self._caps.base_url).rstrip("/")

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._caps

    def static_models(self) -> List[ModelSpec]:
        return list(self._models)

    def _model_map(self) -> Dict[str, ModelSpec]:
        return {m.id: m for m in self._models}

    def list_models(self, api_key: str, timeout: float = 15.0) -> List[ModelSpec]:
        key = (api_key or "").strip()
        if not key:
            return [m for m in self._models if not m.is_retired]
        req = urllib.request.Request(
            f"{self.base_url}/models",
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            method="GET",
        )
        try:
            _code, raw = self._http_opener(req, timeout)
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            cls, ret, msg = classify_network_exception(exc, extra_secrets=(key,))
            raise STTProviderError(msg, status_class=cls, retryable=ret, extra_secrets=(key,)) from exc

        known = self._model_map()
        discovered: List[ModelSpec] = []
        seen = set()
        for item in data.get("data", []) if isinstance(data, dict) else []:
            mid = str(item.get("id", "")).strip() if isinstance(item, dict) else ""
            if not mid or mid in seen:
                continue
            if mid in known:
                if not known[mid].is_retired:
                    discovered.append(known[mid])
                    seen.add(mid)
            elif any(kw in mid.lower() for kw in _AUDIO_KEYWORDS) and "tts" not in mid.lower() and "realtime" not in mid.lower():
                # Unknown newly launched model: flag word timestamps conservatively unless known whisper
                has_ts = "whisper" in mid.lower()
                discovered.append(
                    ModelSpec(
                        id=mid,
                        provider=self._caps.provider_id,
                        name=f"{self._caps.display_name} — {mid}",
                        supports_word_timestamps=has_ts,
                        price_per_min_usd=0.0,
                        max_request_seconds=self._caps.max_request_seconds,
                        max_request_bytes=self._caps.max_request_bytes,
                        notes="Discovered from provider /models endpoint.",
                        is_discovered=True,
                    )
                )
                seen.add(mid)

        # Keep known static models visible even if a key's list response is partial
        for m in self._models:
            if m.id not in seen and not m.is_retired:
                discovered.append(m)
        return discovered

    def check_availability(
        self,
        api_key: str,
        model_id: Optional[str] = None,
        deep: bool = False,
        timeout: float = 15.0,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> AvailabilityResult:
        pid = self._caps.provider_id
        mid = model_id or (self._models[0].id if self._models else "")
        known = self._model_map().get(mid)
        if known and known.is_retired:
            return AvailabilityResult(pid, mid, AvailabilityStatus.RETIRED, reason=known.retired_note or "Model retired.")
        if known and not known.supports_word_timestamps:
            return AvailabilityResult(
                pid,
                mid,
                AvailabilityStatus.NO_WORD_TIMESTAMPS,
                reason="Model does not return word-level timestamps required for speaker mapping.",
            )

        key = (api_key or "").strip()
        if not key:
            return AvailabilityResult(
                pid,
                mid,
                AvailabilityStatus.NEEDS_API_KEY,
                reason=f"Add your {self._caps.display_name} API key in Providers & Keys.",
            )

        req = urllib.request.Request(
            f"{self.base_url}/models",
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            method="GET",
        )
        t0 = time.monotonic()
        try:
            _code, raw = self._http_opener(req, timeout)
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            cls, _ret, msg = classify_network_exception(exc, extra_secrets=(key,))
            code = getattr(exc, "code", None)
            return AvailabilityResult(pid, mid, cls, reason=msg, error_code=code)

        ids = {
            str(it.get("id", "")).strip()
            for it in (payload.get("data", []) if isinstance(payload, dict) else [])
            if isinstance(it, dict)
        }
        if mid and ids and mid not in ids:
            return AvailabilityResult(
                pid,
                mid,
                AvailabilityStatus.NOT_AVAILABLE,
                reason=f"Model '{mid}' was not returned by your {self._caps.display_name} account.",
                latency_ms=latency_ms,
            )

        return AvailabilityResult(
            pid,
            mid,
            AvailabilityStatus.AVAILABLE,
            reason=f"Verified via free /models endpoint ({int(round(latency_ms))} ms).",
            latency_ms=latency_ms,
        )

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
        known = self._model_map().get(model_id)
        if known and known.is_retired:
            raise STTProviderError(f"Model '{model_id}' is retired.", AvailabilityStatus.RETIRED)
        if known and not known.supports_word_timestamps:
            raise STTProviderError(
                f"Model '{model_id}' does not provide word-level timestamps required for speaker mapping.",
                AvailabilityStatus.NO_WORD_TIMESTAMPS,
            )

        key = (api_key or "").strip()
        if not key:
            raise STTProviderError(
                f"{self._caps.display_name} API key is not configured.",
                AvailabilityStatus.NEEDS_API_KEY,
            )

        ext = (audio_format or self._caps.default_chunk_format or "flac").lower().lstrip(".")
        mime = _AUDIO_MIME.get(ext, "application/octet-stream")
        fields: List[Tuple[str, str]] = [
            ("model", model_id),
            ("response_format", "verbose_json"),
            ("timestamp_granularities[]", "word"),
        ]
        lang = (language or "").strip()
        if lang and lang.lower() != "auto":
            # OpenAI/Groq expect ISO-639-1 (e.g. "en" for "en-IN")
            fields.append(("language", lang.split("-", 1)[0].lower()))
        prompt = sanitize_glossary_prompt(glossary_terms)
        if prompt:
            fields.append(("prompt", prompt))

        body, content_type = _build_multipart_body(
            fields=fields,
            file_field="file",
            filename=f"chunk.{ext}",
            content_type=mime,
            file_bytes=audio_bytes,
        )
        req = urllib.request.Request(
            f"{self.base_url}/audio/transcriptions",
            data=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": content_type,
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            _code, raw = self._http_opener(req, timeout)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            cls, ret, msg = classify_network_exception(exc, extra_secrets=(key,))
            raise STTProviderError(
                msg,
                status_class=cls,
                http_status=getattr(exc, "code", None),
                retryable=ret,
                extra_secrets=(key,),
            ) from exc

        words: List[WordStamp] = []
        raw_words = payload.get("words") if isinstance(payload, dict) else None
        if isinstance(raw_words, list):
            for w in raw_words:
                if not isinstance(w, dict):
                    continue
                txt = str(w.get("word", "")).strip()
                if not txt:
                    continue
                ws = float(w.get("start", w.get("start_time", 0.0)))
                we = float(w.get("end", w.get("end_time", ws)))
                words.append(WordStamp(word=txt, start_time=round(ws, 3), end_time=round(max(ws, we), 3)))
        elif isinstance(payload, dict) and payload.get("text"):
            raise STTProviderError(
                f"Provider '{self._caps.provider_id}' model '{model_id}' did not return word-level timestamps.",
                status_class=AvailabilityStatus.NO_WORD_TIMESTAMPS,
            )

        dur = float(payload.get("duration") or 0.0) if isinstance(payload, dict) else 0.0
        if dur <= 0.0 and words:
            dur = max(w.end_time for w in words)
        price = known.price_per_min_usd if known else 0.0
        cost = round((dur / 60.0) * price, 6)
        raw_text = mask_api_keys(str(payload.get("text", "") if isinstance(payload, dict) else ""), (key,))
        return ChunkResult(words=words, duration_sec=dur, uploaded_bytes=len(audio_bytes), cost_usd=cost, raw_text=raw_text)


# ---------------------------------------------------------------------------
# Built-in OpenAI & Groq Provider Factories
# ---------------------------------------------------------------------------

class OpenAIProvider(OpenAICompatibleProvider):
    def __init__(self, http_opener=None, base_url_override: Optional[str] = None) -> None:
        caps = ProviderCapabilities(
            provider_id="openai",
            display_name="OpenAI",
            requires_key=True,
            supports_word_timestamps=True,
            max_request_seconds=600.0,
            max_request_bytes=24 * 1024 * 1024,  # 25 MB hard cap; 24 MB safety margin
            accepted_formats=("flac", "mp3", "mp4", "mpeg", "mpga", "m4a", "ogg", "wav", "webm"),
            languages=("en", "en-IN", "multi"),
            default_chunk_format="flac",
            env_var_name="OPENAI_API_KEY",
            base_url="https://api.openai.com/v1",
            docs_url="https://platform.openai.com/docs/guides/speech-to-text",
            data_retention_url="https://platform.openai.com/docs/models/how-we-use-your-data",
            data_retention_note="API inputs/outputs are NOT used for training. Retained up to 30 days for abuse monitoring.",
            keys_console_url="https://platform.openai.com/api-keys",
            supports_free_probe=True,
        )
        models = [
            ModelSpec(
                id="whisper-1",
                provider="openai",
                name="OpenAI Whisper-1 (Deprecated, sunset Feb 2027)",
                supports_word_timestamps=True,
                price_per_min_usd=0.006,
                max_request_seconds=600.0,
                max_request_bytes=24 * 1024 * 1024,
                notes="Supports verbose_json word timestamps. Deprecated by OpenAI (sunset Feb 26, 2027).",
                indian_english_note="Good general Indian English; slower & costlier than Groq Whisper or Deepgram Nova-3.",
                speed_factor=12.0,
                is_deprecated=True,
                deprecation_note="Scheduled for sunset Feb 26, 2027.",
            ),
            ModelSpec(
                id="gpt-4o-transcribe",
                provider="openai",
                name="OpenAI GPT-4o Transcribe (No word timestamps)",
                supports_word_timestamps=False,
                price_per_min_usd=0.006,
                max_request_seconds=600.0,
                max_request_bytes=24 * 1024 * 1024,
                notes="Unusable for speaker mapping: no native word-level timestamps.",
                is_deprecated=True,
                deprecation_note="Deprecated by OpenAI; lacks word-level timestamps.",
            ),
            ModelSpec(
                id="gpt-transcribe",
                provider="openai",
                name="OpenAI GPT Transcribe (No word timestamps)",
                supports_word_timestamps=False,
                price_per_min_usd=0.0045,
                max_request_seconds=600.0,
                max_request_bytes=24 * 1024 * 1024,
                notes="Unusable for speaker mapping: standard file response omits word-level timestamps.",
            ),
        ]
        super().__init__(caps, models, http_opener=http_opener, base_url_override=base_url_override)


class GroqProvider(OpenAICompatibleProvider):
    def __init__(self, http_opener=None, base_url_override: Optional[str] = None) -> None:
        caps = ProviderCapabilities(
            provider_id="groq",
            display_name="Groq",
            requires_key=True,
            supports_word_timestamps=True,
            max_request_seconds=600.0,
            max_request_bytes=24 * 1024 * 1024,  # 25 MB free tier cap (100 MB developer)
            accepted_formats=("flac", "mp3", "mp4", "mpeg", "mpga", "m4a", "ogg", "wav", "webm"),
            languages=("en", "en-IN", "multi"),
            default_chunk_format="flac",
            env_var_name="GROQ_API_KEY",
            base_url="https://api.groq.com/openai/v1",
            docs_url="https://console.groq.com/docs/speech-to-text",
            data_retention_url="https://console.groq.com/docs/your-data",
            data_retention_note="Zero retention by default for inference (up to 30 days only for reliability/abuse logs).",
            keys_console_url="https://console.groq.com/keys",
            supports_free_probe=True,
        )
        models = [
            ModelSpec(
                id="whisper-large-v3-turbo",
                provider="groq",
                name="Groq Whisper Large v3 Turbo",
                supports_word_timestamps=True,
                price_per_min_usd=0.04 / 60.0,  # $0.04/hr
                max_request_seconds=600.0,
                max_request_bytes=24 * 1024 * 1024,
                notes="Fastest & cheapest cloud Whisper ($0.04/hr). Word timestamps via verbose_json.",
                indian_english_note="Strong multilingual/Indian English vocabulary; occasional hallucination on silence.",
                speed_factor=100.0,
            ),
            ModelSpec(
                id="whisper-large-v3",
                provider="groq",
                name="Groq Whisper Large v3",
                supports_word_timestamps=True,
                price_per_min_usd=0.111 / 60.0,  # $0.111/hr
                max_request_seconds=600.0,
                max_request_bytes=24 * 1024 * 1024,
                notes="Full Whisper Large v3 on LPU ($0.111/hr). Best Whisper accuracy on noise & accents.",
                indian_english_note="Strong accuracy on accented Indian English and technical terminology.",
                speed_factor=60.0,
            ),
        ]
        super().__init__(caps, models, http_opener=http_opener, base_url_override=base_url_override)
