"""
scribe_core/stt_providers/registry.py

Central STT provider registry, real-time availability service (TTL cache,
free probes first, optional 60 s auto-refresh while picker is open, dynamic
model discovery), smart default selection, and consent-strict ordered fallback.
"""

from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .base import (
    AvailabilityResult,
    AvailabilityStatus,
    ModelSpec,
    STTProvider,
    STTProviderError,
    mask_api_keys,
    now_hms,
)
from .chunker import transcribe_with_provider_chunked
from .deepgram_provider import DeepgramProvider
from .keystore import LOCAL_FALLBACK_MODEL_ID, ProviderKeyStore, get_key_store
from .local_provider import LocalWhisperProvider
from .nvidia_provider import NvidiaRivaProvider
from .openai_compat import GroqProvider, OpenAIProvider


def qualify_model_id(provider_id: str, model_id: str) -> str:
    pid = (provider_id or "").strip().lower()
    mid = (model_id or "").strip()
    if pid == "local":
        return mid
    if mid.startswith(f"{pid}:"):
        return mid
    return f"{pid}:{mid}"


def parse_qualified_model_id(qualified: str) -> Tuple[str, str]:
    s = (qualified or "").strip()
    if ":" in s:
        p, m = s.split(":", 1)
        return p.strip().lower(), m.strip()
    if s.startswith("whisper-"):
        return "local", s
    if s.startswith("nvidia/") or s.startswith("openai/"):
        return "nvidia", s
    if s.startswith("nova-"):
        return "deepgram", s
    return "local", s or LOCAL_FALLBACK_MODEL_ID


class AvailabilityService:
    """Thread-safe TTL-cached real-time availability checker with last-checked timestamp."""

    def __init__(self, ttl_sec: float = 60.0) -> None:
        self.ttl_sec = float(ttl_sec)
        self._lock = threading.Lock()
        self._cache: Dict[str, Tuple[float, AvailabilityResult]] = {}
        self._discovered: Dict[str, List[ModelSpec]] = {}
        self._last_checked_hms: str = ""

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._discovered.clear()
            self._last_checked_hms = ""

    @property
    def last_checked(self) -> str:
        with self._lock:
            return self._last_checked_hms

    def get_cached(self, qualified_id: str) -> Optional[AvailabilityResult]:
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(qualified_id)
            if entry is None:
                return None
            ts, res = entry
            if now - ts > self.ttl_sec:
                return None
            return res

    def put(self, qualified_id: str, result: AvailabilityResult) -> None:
        with self._lock:
            self._cache[qualified_id] = (time.monotonic(), result)
            self._last_checked_hms = result.checked_at or now_hms()

    def get_all_cached(self) -> Dict[str, AvailabilityResult]:
        now = time.monotonic()
        with self._lock:
            return {
                k: res
                for k, (ts, res) in self._cache.items()
                if now - ts <= self.ttl_sec
            }

    def set_discovered(self, provider_id: str, models: List[ModelSpec]) -> None:
        with self._lock:
            self._discovered[provider_id] = list(models)

    def get_discovered(self, provider_id: str) -> Optional[List[ModelSpec]]:
        with self._lock:
            val = self._discovered.get(provider_id)
            return list(val) if val is not None else None


class STTProviderRegistry:
    """Registry managing all STT providers, availability checks, defaults, and fallback."""

    def __init__(
        self,
        providers: Optional[Sequence[STTProvider]] = None,
        keystore: Optional[ProviderKeyStore] = None,
        availability_service: Optional[AvailabilityService] = None,
    ) -> None:
        self._keystore = keystore or get_key_store()
        self._avail = availability_service or AvailabilityService(ttl_sec=60.0)
        self._providers: Dict[str, STTProvider] = {}
        default_list = list(providers) if providers is not None else [
            GroqProvider(),
            DeepgramProvider(),
            OpenAIProvider(),
            NvidiaRivaProvider(),
            LocalWhisperProvider(),
        ]
        for prov in default_list:
            self._providers[prov.capabilities.provider_id] = prov

    @property
    def keystore(self) -> ProviderKeyStore:
        return self._keystore

    @property
    def availability(self) -> AvailabilityService:
        return self._avail

    def list_providers(self) -> List[STTProvider]:
        return list(self._providers.values())

    def get_provider(self, provider_id: str) -> Optional[STTProvider]:
        return self._providers.get((provider_id or "").strip().lower())

    def list_models_grouped(self, include_retired: bool = False) -> List[Tuple[STTProvider, List[ModelSpec]]]:
        groups: List[Tuple[STTProvider, List[ModelSpec]]] = []
        for prov in self._providers.values():
            pid = prov.capabilities.provider_id
            disc = self._avail.get_discovered(pid)
            models = disc if disc is not None else prov.static_models()
            if not include_retired:
                models = [m for m in models if not m.is_retired]
            if models:
                groups.append((prov, models))
        return groups

    def get_model_spec(self, qualified_or_id: str) -> Optional[ModelSpec]:
        pid, mid = parse_qualified_model_id(qualified_or_id)
        prov = self.get_provider(pid)
        if prov is None:
            return None
        pool = list(self._avail.get_discovered(pid) or []) + list(prov.static_models())
        for m in pool:
            if m.id == mid:
                return m
        return None

    def estimate_chunks(self, qualified_or_id: str, duration_sec: float) -> int:
        spec = self.get_model_spec(qualified_or_id)
        if spec is None or not spec.max_request_seconds or duration_sec <= spec.max_request_seconds:
            return 1
        eff = max(10.0, float(spec.max_request_seconds) - 10.0)
        return max(1, int(math.ceil(float(duration_sec) / eff)))

    def format_chunk_info(self, qualified_or_id: str, duration_sec: float) -> str:
        spec = self.get_model_spec(qualified_or_id)
        if spec is None or not spec.max_request_seconds or duration_sec <= spec.max_request_seconds:
            return ""
        n = self.estimate_chunks(qualified_or_id, duration_sec)
        return f"This clip will be sent in {n} chunks"

    def estimate_cost(self, qualified_or_id: str, duration_sec: float) -> float:
        spec = self.get_model_spec(qualified_or_id)
        if spec is None or spec.price_per_min_usd <= 0.0:
            return 0.0
        return round((max(0.0, float(duration_sec)) / 60.0) * spec.price_per_min_usd, 4)

    def check_all_availability(
        self,
        force: bool = False,
        deep_grpc: bool = False,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, AvailabilityResult]:
        """
        Check every active model across all providers (free probes first).
        Discovers dynamic model lists when a provider has a key and supports free probing.
        """
        out: Dict[str, AvailabilityResult] = {}
        for prov in self._providers.values():
            caps = prov.capabilities
            pid = caps.provider_id
            api_key = self._keystore.get_api_key(pid) if caps.requires_key else ""
            allowed = self._keystore.is_provider_allowed(pid)

            # Dynamic discovery via free list-models endpoint when key is present
            if caps.supports_free_probe and caps.requires_key and api_key and (force or self._avail.get_discovered(pid) is None):
                try:
                    disc = prov.list_models(api_key)
                    if disc:
                        self._avail.set_discovered(pid, disc)
                except Exception:
                    pass

            models = [m for m in (self._avail.get_discovered(pid) or prov.static_models()) if not m.is_retired]
            # Probe provider once for free HTTPS endpoints to avoid redundant HTTP calls
            provider_probe: Optional[AvailabilityResult] = None
            for m in models:
                qid = qualify_model_id(pid, m.id)
                if not m.supports_word_timestamps:
                    res = AvailabilityResult(
                        pid,
                        m.id,
                        AvailabilityStatus.NO_WORD_TIMESTAMPS,
                        reason="Model does not return word-level timestamps required for speaker mapping.",
                    )
                    self._avail.put(qid, res)
                    out[qid] = res
                    continue

                if not caps.is_local and not allowed:
                    res = AvailabilityResult(
                        pid,
                        m.id,
                        AvailabilityStatus.CONSENT_REQUIRED,
                        reason=f"Audio sharing is OFF for {caps.display_name}. Enable it in Providers & Keys.",
                    )
                    self._avail.put(qid, res)
                    out[qid] = res
                    continue

                if not force:
                    cached = self._avail.get_cached(qid)
                    if cached is not None:
                        out[qid] = cached
                        continue

                if caps.supports_free_probe and not caps.is_local and pid == "deepgram":
                    if provider_probe is None:
                        provider_probe = prov.check_availability(
                            api_key, model_id=m.id, deep=False, status_callback=status_callback
                        )
                    res = AvailabilityResult(
                        pid,
                        m.id,
                        provider_probe.status,
                        reason=provider_probe.reason,
                        latency_ms=provider_probe.latency_ms,
                        error_code=provider_probe.error_code,
                    )
                else:
                    res = prov.check_availability(
                        api_key,
                        model_id=m.id,
                        deep=(deep_grpc and caps.is_grpc),
                        status_callback=status_callback,
                    )
                self._avail.put(qid, res)
                out[qid] = res
        return out

    def select_default_model(
        self,
        availability_map: Optional[Dict[str, AvailabilityResult]] = None,
    ) -> str:
        """
        Choose default model:
          1) Saved user default (if not retired, supports word timestamps, and allowed/local)
          2) Cheapest (tie-break: fastest) ALLOWED + AVAILABLE cloud model
          3) Local Whisper large-v3-turbo
        """
        amap = availability_map or self._avail.get_all_cached()
        saved = self._keystore.get_default_model()
        if saved:
            spid, _smid = parse_qualified_model_id(saved)
            spec = self.get_model_spec(saved)
            if (
                spec is not None
                and not spec.is_retired
                and spec.supports_word_timestamps
                and (spid == "local" or self._keystore.is_provider_allowed(spid))
            ):
                av = amap.get(saved)
                if av is None or av.status == AvailabilityStatus.AVAILABLE:
                    return saved

        cloud_candidates: List[Tuple[float, float, str]] = []
        for prov, models in self.list_models_grouped(include_retired=False):
            pid = prov.capabilities.provider_id
            if pid == "local" or not self._keystore.is_provider_allowed(pid):
                continue
            for m in models:
                if not m.supports_word_timestamps:
                    continue
                qid = qualify_model_id(pid, m.id)
                av = amap.get(qid)
                if av is not None and av.status == AvailabilityStatus.AVAILABLE:
                    cloud_candidates.append((m.price_per_min_usd, -m.speed_factor, qid))

        if cloud_candidates:
            cloud_candidates.sort()
            return cloud_candidates[0][2]

        return LOCAL_FALLBACK_MODEL_ID

    def build_effective_fallback_chain(self, primary_qualified_id: str) -> List[str]:
        """
        Build ordered execution chain:
          [primary] + allowed user-ordered fallbacks + [local whisper-large-v3-turbo]
        Never includes a disallowed cloud provider.
        """
        chain: List[str] = []
        seen = set()

        def _add(qid: str) -> None:
            if not qid or qid in seen:
                return
            pid, _mid = parse_qualified_model_id(qid)
            if pid != "local" and not self._keystore.is_provider_allowed(pid):
                return
            seen.add(qid)
            chain.append(qid)

        _add(primary_qualified_id)
        for item in self._keystore.get_fallback_order():
            _add(item)
        if LOCAL_FALLBACK_MODEL_ID not in seen:
            chain.append(LOCAL_FALLBACK_MODEL_ID)
        return chain

    def transcribe_with_fallback(
        self,
        primary_qualified_id: str,
        wav_path: str,
        ffmpeg_bin: str,
        language: str = "en",
        glossary_terms: Optional[Sequence[str]] = None,
        resume_dir: Optional[str] = None,
        encoder_fn: Optional[Callable[..., bytes]] = None,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        status_callback: Optional[Callable[[str], None]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """
        Execute transcription using *primary_qualified_id* and fall back strictly
        along the user's allowed fallback order (always ending with local Whisper).
        Never switches to an un-consented or unlisted cloud provider.
        """
        chain = self.build_effective_fallback_chain(primary_qualified_id)
        failover_events: List[Dict[str, Any]] = []
        last_err: Optional[BaseException] = None
        t_start = time.monotonic()

        # Check primary consent explicitly before building chain silently
        p_pid, _ = parse_qualified_model_id(primary_qualified_id)
        if p_pid != "local" and not self._keystore.is_provider_allowed(p_pid):
            prov_obj = self.get_provider(p_pid)
            p_name = prov_obj.capabilities.display_name if prov_obj else p_pid
            raise STTProviderError(
                f"Audio sharing is OFF for {p_name}. Enable it in Providers & Keys before sending audio.",
                status_class=AvailabilityStatus.CONSENT_REQUIRED,
                retryable=False,
            )

        for attempt_idx, qid in enumerate(chain):
            pid, mid = parse_qualified_model_id(qid)
            prov = self.get_provider(pid)
            if prov is None:
                continue
            allowed = self._keystore.is_provider_allowed(pid)
            if pid != "local" and not allowed:
                continue
            spec = self.get_model_spec(qid)
            if spec and spec.is_retired:
                continue

            api_key = self._keystore.get_api_key(pid) if prov.capabilities.requires_key else ""
            resume_path = None
            if resume_dir:
                safe_name = f"{pid}_{mid}".replace("/", "_").replace(":", "_")
                resume_path = f"{resume_dir.rstrip(chr(92) + '/')}/{safe_name}_chunks.json"

            try:
                out = transcribe_with_provider_chunked(
                    provider=prov,
                    model_id=mid,
                    wav_path=wav_path,
                    api_key=api_key,
                    ffmpeg_bin=ffmpeg_bin,
                    is_allowed=allowed,
                    max_seconds=spec.max_request_seconds if spec else prov.capabilities.max_request_seconds,
                    max_bytes=spec.max_request_bytes if spec else prov.capabilities.max_request_bytes,
                    audio_format=prov.capabilities.default_chunk_format,
                    language=language,
                    glossary_terms=glossary_terms,
                    resume_state_path=resume_path,
                    encoder_fn=encoder_fn,
                    sleep_fn=sleep_fn,
                    progress_callback=progress_callback,
                    status_callback=status_callback,
                )
                out["qualified_model_id"] = qid
                out["failover_events"] = failover_events
                out["failover_time_sec"] = round(time.monotonic() - t_start, 2) if failover_events else 0.0
                return out
            except Exception as exc:
                last_err = exc
                safe_reason = mask_api_keys(str(exc), extra_secrets=(api_key,))
                next_qid = chain[attempt_idx + 1] if attempt_idx + 1 < len(chain) else None
                failover_events.append({
                    "from": qid,
                    "to": next_qid or "",
                    "reason": safe_reason,
                    "status_class": getattr(exc, "status_class", AvailabilityStatus.SERVER_ERROR),
                    "at": now_hms(),
                })
                if status_callback and next_qid:
                    status_callback(f"Failover: {qid} -> {next_qid} ({safe_reason})")

        raise STTProviderError(
            f"All allowed STT providers failed. Last error: {last_err}",
            status_class=getattr(last_err, "status_class", AvailabilityStatus.SERVER_ERROR),
        )


_GLOBAL_REGISTRY: Optional[STTProviderRegistry] = None
_GLOBAL_REG_LOCK = threading.Lock()


def get_provider_registry() -> STTProviderRegistry:
    global _GLOBAL_REGISTRY
    with _GLOBAL_REG_LOCK:
        if _GLOBAL_REGISTRY is None:
            _GLOBAL_REGISTRY = STTProviderRegistry()
        return _GLOBAL_REGISTRY
