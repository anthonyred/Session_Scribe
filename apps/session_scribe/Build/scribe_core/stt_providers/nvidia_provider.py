"""
scribe_core/stt_providers/nvidia_provider.py

Adapter wrapping the existing NVIDIA Riva gRPC cloud_engine.py under the
unified STTProvider interface. Adds cold-start deadline (120 s) + user-friendly
worker startup message, and marks legacy nvidia/parakeet-ctc-1.1b as retired.
"""

from __future__ import annotations

import time
from typing import Any, Callable, List, Optional

from scribe_core import cloud_engine, model_registry
from .base import (
    AvailabilityResult,
    AvailabilityStatus,
    ChunkResult,
    ModelSpec,
    ProviderCapabilities,
    STTProvider,
    STTProviderError,
    WordStamp,
    mask_api_keys,
)

NVIDIA_COLD_START_DEADLINE_SEC = 120.0
NVIDIA_COLD_START_MESSAGE = "Waiting for NVIDIA to start a worker (can take up to 2 minutes)"


class NvidiaRivaProvider(STTProvider):
    def __init__(self, riva_client_module: Any = None) -> None:
        self._riva_client_module = riva_client_module
        self._caps = ProviderCapabilities(
            provider_id="nvidia",
            display_name="NVIDIA Riva",
            requires_key=True,
            supports_word_timestamps=True,
            max_request_seconds=120.0,
            max_request_bytes=3_900_000,
            accepted_formats=("wav",),  # Riva offline_recognize expects LINEAR_PCM 16 kHz mono
            languages=("en", "en-IN", "multi"),
            default_chunk_format="wav",
            env_var_name="NVIDIA_API_KEY",
            base_url="grpc.nvcf.nvidia.com:443",
            docs_url="https://docs.nvidia.com/nim/riva/asr/latest/index.html",
            data_retention_url="https://www.nvidia.com/en-us/about-nvidia/privacy-policy/",
            data_retention_note="Hosted NVCF free tier is ephemeral for inference, subject to NVIDIA API terms & worker cold starts.",
            keys_console_url="https://build.nvidia.com/",
            supports_free_probe=False,
            is_grpc=True,
        )
        self._models = [
            ModelSpec(
                id="nvidia/parakeet-tdt-0.6b-v2",
                provider="nvidia",
                name="NVIDIA Parakeet TDT 0.6B v2 (Cloud Riva)",
                supports_word_timestamps=True,
                price_per_min_usd=0.003,
                max_request_seconds=120.0,
                max_request_bytes=3_900_000,
                notes="Free hosted tier may experience cold starts up to 2 minutes.",
                speed_factor=18.0,
                function_id="d3fe9151-442b-4204-a70d-5fcc597fd610",
                endpoint="grpc.nvcf.nvidia.com:443",
            ),
            ModelSpec(
                id="openai/whisper-large-v3",
                provider="nvidia",
                name="NVIDIA Whisper Large v3 (Cloud Riva)",
                supports_word_timestamps=True,
                price_per_min_usd=0.006,
                max_request_seconds=120.0,
                max_request_bytes=3_900_000,
                notes="Hosted function ID may return NOT_FOUND depending on NVIDIA account.",
                speed_factor=8.0,
                function_id="b702f636-f60c-4a3d-a6f4-f3568c13bd7d",
                endpoint="grpc.nvcf.nvidia.com:443",
            ),
            ModelSpec(
                id="nvidia/parakeet-ctc-1.1b",
                provider="nvidia",
                name="NVIDIA Parakeet CTC 1.1B (Cloud Riva, Legacy)",
                supports_word_timestamps=True,
                price_per_min_usd=0.003,
                max_request_seconds=120.0,
                max_request_bytes=3_900_000,
                is_retired=True,
                retired_note="Superseded by NVIDIA Parakeet TDT 0.6B v2.",
                function_id="d3fe9151-442b-4204-a70d-5fcc597fd610",
                endpoint="grpc.nvcf.nvidia.com:443",
            ),
        ]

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
        timeout: float = NVIDIA_COLD_START_DEADLINE_SEC,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> AvailabilityResult:
        mid = model_id or "nvidia/parakeet-tdt-0.6b-v2"
        spec = self._model_map().get(mid)
        reg = model_registry.get_model(mid)
        if (spec and spec.is_retired) or (reg and reg.is_retired):
            note = (spec.retired_note if spec else "") or (reg.retired_note if reg else "Retired model.")
            return AvailabilityResult("nvidia", mid, AvailabilityStatus.RETIRED, reason=note)

        key = (api_key or "").strip()
        if not key:
            return AvailabilityResult(
                "nvidia",
                mid,
                AvailabilityStatus.NEEDS_API_KEY,
                reason="Add your NVIDIA API key in Providers & Keys (or Build\\.env).",
            )

        prof = cloud_engine.resolve_profile_for_model(mid)
        if prof is None or not prof.function_id:
            return AvailabilityResult(
                "nvidia",
                mid,
                AvailabilityStatus.NOT_AVAILABLE,
                reason="No NVIDIA NVCF function ID configured for this model.",
            )

        if not deep:
            # Free-first probe: reuse session cache without sending audio bytes
            cached = cloud_engine.get_cached_model_availability(mid)
            if cached is not None:
                st = cached.get("status", "unknown")
                if st == "available":
                    return AvailabilityResult("nvidia", mid, AvailabilityStatus.AVAILABLE, reason=cached.get("reason", ""))
                if st == "unavailable":
                    cls = AvailabilityStatus.INVALID_KEY if cached.get("error_class") == cloud_engine.FAILOVER_AUTH else AvailabilityStatus.NOT_AVAILABLE
                    return AvailabilityResult("nvidia", mid, cls, reason=cached.get("reason", ""))
            return AvailabilityResult(
                "nvidia",
                mid,
                AvailabilityStatus.TIMEOUT,
                reason="gRPC service has no free list endpoint; use Deep check (0.5 s silence) to verify worker availability.",
            )

        if status_callback:
            status_callback(NVIDIA_COLD_START_MESSAGE)

        t0 = time.monotonic()
        ok, msg = cloud_engine.test_riva_connection(
            key,
            prof,
            riva_client_module=self._riva_client_module,
            timeout_sec=max(NVIDIA_COLD_START_DEADLINE_SEC, float(timeout)),
        )
        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
        safe_msg = mask_api_keys(msg, extra_secrets=(key,))
        if ok:
            return AvailabilityResult("nvidia", mid, AvailabilityStatus.AVAILABLE, reason=safe_msg, latency_ms=latency_ms)

        err_cls, _ret = cloud_engine.classify_cloud_error(Exception(safe_msg), safe_msg)
        if err_cls == cloud_engine.FAILOVER_FUNCTION_NOT_FOUND:
            return AvailabilityResult("nvidia", mid, AvailabilityStatus.NOT_AVAILABLE, reason=cloud_engine.UNAVAILABLE_MODEL_MESSAGE, latency_ms=latency_ms)
        if err_cls in (cloud_engine.FAILOVER_AUTH, cloud_engine.FAILOVER_KEY_NOT_FOUND):
            return AvailabilityResult("nvidia", mid, AvailabilityStatus.INVALID_KEY, reason="NVIDIA API key rejected.", latency_ms=latency_ms)
        if err_cls == cloud_engine.FAILOVER_QUOTA:
            return AvailabilityResult("nvidia", mid, AvailabilityStatus.QUOTA_EXCEEDED, reason="NVIDIA credits/quota exhausted.", latency_ms=latency_ms)
        if err_cls == cloud_engine.FAILOVER_RATE_LIMIT:
            return AvailabilityResult("nvidia", mid, AvailabilityStatus.RATE_LIMITED, reason="NVIDIA rate limit reached.", latency_ms=latency_ms)
        if err_cls == cloud_engine.FAILOVER_TIMEOUT:
            return AvailabilityResult("nvidia", mid, AvailabilityStatus.TIMEOUT, reason=f"{NVIDIA_COLD_START_MESSAGE}. Last error: {safe_msg}", latency_ms=latency_ms)
        return AvailabilityResult("nvidia", mid, AvailabilityStatus.SERVER_ERROR, reason=safe_msg, latency_ms=latency_ms)

    def transcribe_chunk(
        self,
        audio_bytes: bytes,
        audio_format: str,
        model_id: str,
        api_key: str,
        language: str = "en",
        glossary_terms: Optional[List[str]] = None,
        timeout: float = NVIDIA_COLD_START_DEADLINE_SEC,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> ChunkResult:
        prof = cloud_engine.resolve_profile_for_model(model_id)
        if prof is None:
            raise STTProviderError(
                cloud_engine.UNAVAILABLE_MODEL_MESSAGE,
                AvailabilityStatus.NOT_AVAILABLE,
            )
        if status_callback:
            status_callback(NVIDIA_COLD_START_MESSAGE)

        eff_timeout = max(NVIDIA_COLD_START_DEADLINE_SEC, float(timeout or 0.0))
        try:
            raw_words = cloud_engine.transcribe_audio_chunk_riva(
                audio_bytes=audio_bytes,
                profile=prof,
                api_key=api_key,
                glossary_terms=glossary_terms,
                riva_client_module=self._riva_client_module,
                timeout_sec=eff_timeout,
            )
        except Exception as exc:
            cls_str, ret = cloud_engine.classify_cloud_error(exc, str(exc))
            mapped = {
                cloud_engine.FAILOVER_KEY_NOT_FOUND: AvailabilityStatus.NEEDS_API_KEY,
                cloud_engine.FAILOVER_AUTH: AvailabilityStatus.INVALID_KEY,
                cloud_engine.FAILOVER_FUNCTION_NOT_FOUND: AvailabilityStatus.NOT_AVAILABLE,
                cloud_engine.FAILOVER_QUOTA: AvailabilityStatus.QUOTA_EXCEEDED,
                cloud_engine.FAILOVER_RATE_LIMIT: AvailabilityStatus.RATE_LIMITED,
                cloud_engine.FAILOVER_TIMEOUT: AvailabilityStatus.TIMEOUT,
                cloud_engine.FAILOVER_NETWORK_TLS: AvailabilityStatus.OFFLINE,
            }.get(cls_str, AvailabilityStatus.SERVER_ERROR)
            msg = cloud_engine.UNAVAILABLE_MODEL_MESSAGE if mapped == AvailabilityStatus.NOT_AVAILABLE else str(exc)
            raise STTProviderError(msg, status_class=mapped, retryable=ret, extra_secrets=(api_key,)) from exc

        words = [
            WordStamp(
                word=w.word,
                start_time=float(w.start_time),
                end_time=float(w.end_time),
            )
            for w in raw_words
        ]
        dur = len(audio_bytes) / 32000.0 if audio_format == "wav" else (max((w.end_time for w in words), default=0.0))
        spec = self._model_map().get(model_id)
        cost = round((dur / 60.0) * (spec.price_per_min_usd if spec else 0.003), 6)
        raw_text = " ".join(w.word for w in words)
        return ChunkResult(words=words, duration_sec=dur, uploaded_bytes=len(audio_bytes), cost_usd=cost, raw_text=raw_text)
