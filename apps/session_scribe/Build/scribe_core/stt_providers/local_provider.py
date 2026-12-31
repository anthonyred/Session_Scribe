"""
scribe_core/stt_providers/local_provider.py

Offline local OpenAI Whisper provider adapter. Always allowed, zero cost,
nothing ever leaves the machine, and always the final fallback.
"""

from __future__ import annotations

import os
import tempfile
from typing import Callable, List, Optional

from .base import (
    AvailabilityResult,
    AvailabilityStatus,
    ChunkResult,
    ModelSpec,
    ProviderCapabilities,
    STTProvider,
    STTProviderError,
    WordStamp,
)


class LocalWhisperProvider(STTProvider):
    def __init__(self, transcriber_fn: Optional[Callable[..., dict]] = None) -> None:
        self._transcriber_fn = transcriber_fn
        self._caps = ProviderCapabilities(
            provider_id="local",
            display_name="Local Whisper (Offline)",
            requires_key=False,
            supports_word_timestamps=True,
            max_request_seconds=None,
            max_request_bytes=None,
            accepted_formats=("wav", "flac", "mp3", "m4a", "ogg"),
            languages=("en", "en-IN", "multi"),
            default_chunk_format="wav",
            env_var_name="",
            base_url="",
            docs_url="https://github.com/openai/whisper",
            data_retention_url="",
            data_retention_note="100% local on this PC. Zero audio leaves your machine.",
            keys_console_url="",
            supports_free_probe=True,
            is_local=True,
        )
        self._models = [
            ModelSpec(
                id="whisper-large-v3-turbo",
                provider="local",
                name="Whisper Large v3 Turbo (Local)",
                supports_word_timestamps=True,
                price_per_min_usd=0.0,
                max_request_seconds=None,
                max_request_bytes=None,
                notes="Fast, high-accuracy local multilingual fallback (~3.2 GB VRAM).",
                speed_factor=6.0,
                vram_mb=3200,
            ),
            ModelSpec(
                id="whisper-medium",
                provider="local",
                name="Whisper Medium (Local, Default)",
                supports_word_timestamps=True,
                price_per_min_usd=0.0,
                max_request_seconds=None,
                max_request_bytes=None,
                notes="Balanced accuracy & speed (~2.5 GB VRAM).",
                speed_factor=4.0,
                vram_mb=2500,
            ),
            ModelSpec(
                id="whisper-small",
                provider="local",
                name="Whisper Small (Local)",
                supports_word_timestamps=True,
                price_per_min_usd=0.0,
                max_request_seconds=None,
                max_request_bytes=None,
                notes="Lightweight local model (~1.2 GB VRAM).",
                speed_factor=8.0,
                vram_mb=1200,
            ),
            ModelSpec(
                id="whisper-base",
                provider="local",
                name="Whisper Base (Local)",
                supports_word_timestamps=True,
                price_per_min_usd=0.0,
                max_request_seconds=None,
                max_request_bytes=None,
                notes="Very fast local model (~0.5 GB VRAM).",
                speed_factor=15.0,
                vram_mb=500,
            ),
            ModelSpec(
                id="whisper-tiny",
                provider="local",
                name="Whisper Tiny (Local)",
                supports_word_timestamps=True,
                price_per_min_usd=0.0,
                max_request_seconds=None,
                max_request_bytes=None,
                notes="Fastest local sanity-check model (~0.4 GB VRAM).",
                speed_factor=25.0,
                vram_mb=400,
            ),
        ]

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._caps

    def static_models(self) -> List[ModelSpec]:
        return list(self._models)

    def check_availability(
        self,
        api_key: str = "",
        model_id: Optional[str] = None,
        deep: bool = False,
        timeout: float = 5.0,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> AvailabilityResult:
        mid = model_id or "whisper-large-v3-turbo"
        return AvailabilityResult(
            "local",
            mid,
            AvailabilityStatus.AVAILABLE,
            reason="Runs locally on this PC (nothing sent to cloud).",
            latency_ms=0.0,
        )

    def transcribe_chunk(
        self,
        audio_bytes: bytes,
        audio_format: str,
        model_id: str,
        api_key: str = "",
        language: str = "en",
        glossary_terms: Optional[List[str]] = None,
        timeout: float = 600.0,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> ChunkResult:
        w_name = model_id.replace("whisper-", "", 1) if model_id.startswith("whisper-") else model_id
        lang = None if not language or language.lower() == "auto" else language.split("-", 1)[0].lower()

        if self._transcriber_fn is not None:
            result = self._transcriber_fn(audio_bytes, model_name=w_name, language=lang, glossary_terms=glossary_terms)
        else:
            fd, tmp_p = tempfile.mkstemp(suffix=f".{audio_format or 'wav'}")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(audio_bytes)
                import whisper  # lazy import so startup stays fast

                model = whisper.load_model(w_name)
                result = model.transcribe(tmp_p, language=lang, word_timestamps=True)
            except Exception as exc:
                raise STTProviderError(f"Local Whisper failed: {exc}", AvailabilityStatus.SERVER_ERROR) from exc
            finally:
                if os.path.exists(tmp_p):
                    try:
                        os.remove(tmp_p)
                    except OSError:
                        pass

        words: List[WordStamp] = []
        for seg in (result or {}).get("segments", []):
            seg_words = seg.get("words") or []
            if seg_words:
                for w in seg_words:
                    txt = str(w.get("word", "")).strip()
                    if not txt:
                        continue
                    ws = float(w.get("start", seg.get("start", 0.0)))
                    we = float(w.get("end", ws))
                    words.append(WordStamp(word=txt, start_time=round(ws, 3), end_time=round(max(ws, we), 3)))
            else:
                text = str(seg.get("text", "")).strip()
                if text:
                    ws = float(seg.get("start", 0.0))
                    we = float(seg.get("end", ws))
                    toks = text.split()
                    step = (we - ws) / max(1, len(toks))
                    for i, tok in enumerate(toks):
                        words.append(WordStamp(word=tok, start_time=round(ws + i * step, 3), end_time=round(ws + (i + 1) * step, 3)))

        dur = max((w.end_time for w in words), default=0.0)
        return ChunkResult(
            words=words,
            duration_sec=dur,
            uploaded_bytes=0,
            cost_usd=0.0,
            raw_text=str((result or {}).get("text", "")),
        )
