"""
scribe_core/stt_providers/deepgram_provider.py

Deepgram pre-recorded HTTPS speech-to-text client (supports Nova-3, Indian English
en-IN, regional India endpoint https://api.in.deepgram.com/v1, and mip_opt_out=true
for zero Model Improvement Program retention).
"""

from __future__ import annotations

import json
import time
from typing import Callable, List, Optional, Tuple
import urllib.parse
import urllib.request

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

_AUDIO_MIME = {
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
}


def _urlopen_default(req: urllib.request.Request, timeout: float = 30.0) -> Tuple[int, bytes]:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(getattr(resp, "status", 200)), resp.read()


class DeepgramProvider(STTProvider):
    def __init__(
        self,
        http_opener: Optional[Callable[[urllib.request.Request, float], Tuple[int, bytes]]] = None,
        base_url_override: Optional[str] = None,
    ) -> None:
        self._caps = ProviderCapabilities(
            provider_id="deepgram",
            display_name="Deepgram",
            requires_key=True,
            supports_word_timestamps=True,
            max_request_seconds=600.0,
            max_request_bytes=24 * 1024 * 1024,  # API allows 2 GB; chunk conservatively for progress/resume
            accepted_formats=("flac", "ogg", "opus", "wav", "mp3", "m4a", "webm"),
            languages=("en", "en-IN", "multi"),
            default_chunk_format="flac",
            env_var_name="DEEPGRAM_API_KEY",
            base_url="https://api.deepgram.com/v1",
            docs_url="https://developers.deepgram.com/docs/pre-recorded-audio",
            data_retention_url="https://developers.deepgram.com/docs/model-improvement-partnership-program",
            data_retention_note="Always sends mip_opt_out=true (no training retention). Supports India endpoint api.in.deepgram.com.",
            keys_console_url="https://console.deepgram.com/",
            supports_free_probe=True,
        )
        self._models = [
            ModelSpec(
                id="nova-3",
                provider="deepgram",
                name="Deepgram Nova-3 (English / en-IN)",
                supports_word_timestamps=True,
                price_per_min_usd=0.0043,
                max_request_seconds=600.0,
                max_request_bytes=24 * 1024 * 1024,
                notes="Top accuracy for Indian English (en-IN) & smart formatting. Sends mip_opt_out=true.",
                indian_english_note="Best-in-class for Indian English accents & Hinglish code-switching.",
                speed_factor=40.0,
            ),
            ModelSpec(
                id="nova-3-multilingual",
                provider="deepgram",
                name="Deepgram Nova-3 Multilingual (Code-Switching)",
                supports_word_timestamps=True,
                price_per_min_usd=0.0052,
                max_request_seconds=600.0,
                max_request_bytes=24 * 1024 * 1024,
                notes="Best for mixed-language / code-switched event sessions. Sends mip_opt_out=true.",
                indian_english_note="Handles multi-accent English + Hindi/regional code-switching natively.",
                speed_factor=35.0,
            ),
        ]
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

    def _model_map(self):
        return {m.id: m for m in self._models}

    def check_availability(
        self,
        api_key: str,
        model_id: Optional[str] = None,
        deep: bool = False,
        timeout: float = 15.0,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> AvailabilityResult:
        pid = self._caps.provider_id
        mid = model_id or "nova-3"
        key = (api_key or "").strip()
        if not key:
            return AvailabilityResult(
                pid,
                mid,
                AvailabilityStatus.NEEDS_API_KEY,
                reason="Add your Deepgram API key in Providers & Keys.",
            )

        req = urllib.request.Request(
            f"{self.base_url}/projects",
            headers={"Authorization": f"Token {key}", "Accept": "application/json"},
            method="GET",
        )
        t0 = time.monotonic()
        try:
            _code, raw = self._http_opener(req, timeout)
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            cls, _ret, msg = classify_network_exception(exc, extra_secrets=(key,))
            return AvailabilityResult(pid, mid, cls, reason=msg, error_code=getattr(exc, "code", None))

        return AvailabilityResult(
            pid,
            mid,
            AvailabilityStatus.AVAILABLE,
            reason=f"Verified via free /v1/projects endpoint ({int(round(latency_ms))} ms).",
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
        key = (api_key or "").strip()
        if not key:
            raise STTProviderError("Deepgram API key is not configured.", AvailabilityStatus.NEEDS_API_KEY)

        dg_model = "nova-3"
        dg_lang = (language or "en").strip() or "en"
        if model_id == "nova-3-multilingual":
            dg_lang = "multi"
        elif dg_lang.lower() == "auto":
            dg_lang = "multi"

        params = {
            "model": dg_model,
            "smart_format": "true",
            "punctuate": "true",
            "mip_opt_out": "true",  # strict zero-training opt-out
            "language": dg_lang,
        }
        url = f"{self.base_url}/listen?{urllib.parse.urlencode(params)}"
        ext = (audio_format or self._caps.default_chunk_format or "flac").lower().lstrip(".")
        req = urllib.request.Request(
            url,
            data=audio_bytes,
            headers={
                "Authorization": f"Token {key}",
                "Content-Type": _AUDIO_MIME.get(ext, "audio/flac"),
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

        results = payload.get("results", {}) if isinstance(payload, dict) else {}
        channels = results.get("channels", []) if isinstance(results, dict) else []
        alt = (channels[0].get("alternatives", [{}])[0]) if channels else {}
        raw_words = alt.get("words", []) if isinstance(alt, dict) else []

        words: List[WordStamp] = []
        for w in raw_words:
            if not isinstance(w, dict):
                continue
            txt = str(w.get("punctuated_word") or w.get("word") or "").strip()
            if not txt:
                continue
            ws = float(w.get("start", 0.0))
            we = float(w.get("end", ws))
            conf = float(w["confidence"]) if w.get("confidence") is not None else None
            words.append(WordStamp(word=txt, start_time=round(ws, 3), end_time=round(max(ws, we), 3), confidence=conf))

        if not words and alt.get("transcript"):
            raise STTProviderError(
                "Deepgram response did not include word-level timestamps.",
                status_class=AvailabilityStatus.NO_WORD_TIMESTAMPS,
            )

        meta = payload.get("metadata", {}) if isinstance(payload, dict) else {}
        dur = float(meta.get("duration") or 0.0)
        if dur <= 0.0 and words:
            dur = max(w.end_time for w in words)

        spec = self._model_map().get(model_id)
        price = spec.price_per_min_usd if spec else 0.0043
        cost = round((dur / 60.0) * price, 6)
        raw_text = mask_api_keys(str(alt.get("transcript", "") if isinstance(alt, dict) else ""), (key,))
        return ChunkResult(words=words, duration_sec=dur, uploaded_bytes=len(audio_bytes), cost_usd=cost, raw_text=raw_text)
