"""
gui_qt/controllers/providers_controller.py

Pure-Python controller (zero Qt imports) for the Providers & Keys dialog and
provider-grouped model picker data across Qt Stage 3.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from scribe_core.stt_providers import (
    AvailabilityResult,
    AvailabilityStatus,
    LOCAL_FALLBACK_MODEL_ID,
    ModelSpec,
    STTProvider,
    STTProviderRegistry,
    get_provider_registry,
    mask_api_keys,
    parse_qualified_model_id,
    qualify_model_id,
)


@dataclass
class ProviderSummary:
    provider_id: str
    display_name: str
    requires_key: bool
    has_key: bool
    key_source: str          # "dpapi" | "env" | "none"
    masked_last4: str
    allowed: bool
    data_retention_note: str
    data_retention_url: str
    keys_console_url: str
    endpoint: str
    is_local: bool
    is_grpc: bool


@dataclass
class PickerRow:
    qualified_id: str
    provider_id: str
    provider_name: str
    model_id: str
    model_name: str
    price_per_min_usd: float
    est_cost_usd: float
    chunk_count: int
    chunk_info: str
    status: str
    status_label: str
    status_reason: str
    selectable: bool
    is_deprecated: bool
    supports_word_timestamps: bool


class ProvidersController:
    """Zero-Qt orchestration for API keys (DPAPI), consent, fallback order, and probes."""

    def __init__(self, registry: Optional[STTProviderRegistry] = None) -> None:
        self.registry = registry or get_provider_registry()

    def list_provider_summaries(self) -> List[ProviderSummary]:
        out: List[ProviderSummary] = []
        ks = self.registry.keystore
        for prov in self.registry.list_providers():
            caps = prov.capabilities
            pid = caps.provider_id
            _key, src, m4 = ks.get_api_key_info(pid) if caps.requires_key else ("", "none", "")
            ep = ks.get_provider_endpoint(pid) or caps.base_url
            out.append(
                ProviderSummary(
                    provider_id=pid,
                    display_name=caps.display_name,
                    requires_key=caps.requires_key,
                    has_key=bool(src != "none"),
                    key_source=src,
                    masked_last4=m4,
                    allowed=ks.is_provider_allowed(pid),
                    data_retention_note=caps.data_retention_note,
                    data_retention_url=caps.data_retention_url,
                    keys_console_url=caps.keys_console_url,
                    endpoint=ep,
                    is_local=caps.is_local,
                    is_grpc=caps.is_grpc,
                )
            )
        return out

    def save_key(self, provider_id: str, api_key: str) -> str:
        """Save key via DPAPI and return masked last-4 string (never returns raw key)."""
        self.registry.keystore.set_api_key(provider_id, api_key)
        self.registry.availability.clear()
        _k, _src, m4 = self.registry.keystore.get_api_key_info(provider_id)
        return m4

    def remove_key(self, provider_id: str) -> None:
        self.registry.keystore.remove_api_key(provider_id)
        self.registry.availability.clear()

    def set_allowed(self, provider_id: str, allowed: bool) -> None:
        self.registry.keystore.set_provider_allowed(provider_id, allowed)
        self.registry.availability.clear()

    def set_endpoint(self, provider_id: str, endpoint: str) -> None:
        self.registry.keystore.set_provider_endpoint(provider_id, endpoint)
        prov = self.registry.get_provider(provider_id)
        if prov is not None and hasattr(prov, "_base_url_override"):
            prov._base_url_override = (endpoint or "").strip().rstrip("/")
        self.registry.availability.clear()

    def get_fallback_order(self) -> List[str]:
        return self.registry.keystore.get_fallback_order()

    def set_fallback_order(self, order: Sequence[str]) -> List[str]:
        return self.registry.keystore.set_fallback_order(order)

    def available_fallback_candidates(self) -> List[Tuple[str, str]]:
        """Return [(qualified_id, label)] for all allowed non-retired cloud models."""
        out: List[Tuple[str, str]] = []
        ks = self.registry.keystore
        for prov, models in self.registry.list_models_grouped(include_retired=False):
            pid = prov.capabilities.provider_id
            if pid == "local" or not ks.is_provider_allowed(pid):
                continue
            for m in models:
                if not m.supports_word_timestamps:
                    continue
                out.append((qualify_model_id(pid, m.id), f"{prov.capabilities.display_name} — {m.name}"))
        return out

    def worker_test_provider(
        self,
        emit_progress: Callable[[int, str], None],
        _token,
        provider_id: str,
        deep: bool = False,
    ) -> AvailabilityResult:
        prov = self.registry.get_provider(provider_id)
        if prov is None:
            return AvailabilityResult(provider_id, "", AvailabilityStatus.NOT_AVAILABLE, reason="Unknown provider.")
        emit_progress(30, f"Testing {prov.capabilities.display_name}...")
        key = self.registry.keystore.get_api_key(provider_id) if prov.capabilities.requires_key else ""
        res = prov.check_availability(
            key,
            deep=deep,
            status_callback=lambda msg: emit_progress(55, mask_api_keys(msg, (key,))),
        )
        res.reason = mask_api_keys(res.reason, (key,))
        emit_progress(100, res.label)
        return res

    def worker_check_all_models(
        self,
        emit_progress: Callable[[int, str], None],
        _token,
        force: bool = False,
        deep_grpc: bool = False,
    ) -> Tuple[Dict[str, AvailabilityResult], str]:
        emit_progress(20, "Checking STT providers...")
        results = self.registry.check_all_availability(
            force=force,
            deep_grpc=deep_grpc,
            status_callback=lambda msg: emit_progress(60, mask_api_keys(msg)),
        )
        last = self.registry.availability.last_checked
        emit_progress(100, f"Checked at {last}" if last else "Check complete")
        return results, last

    def build_picker_rows(
        self,
        duration_sec: float = 0.0,
        availability_map: Optional[Dict[str, AvailabilityResult]] = None,
    ) -> List[PickerRow]:
        amap = availability_map if availability_map is not None else self.registry.availability.get_all_cached()
        rows: List[PickerRow] = []
        ks = self.registry.keystore
        for prov, models in self.registry.list_models_grouped(include_retired=False):
            caps = prov.capabilities
            pid = caps.provider_id
            allowed = ks.is_provider_allowed(pid)
            for m in models:
                qid = qualify_model_id(pid, m.id)
                av = amap.get(qid)
                if not m.supports_word_timestamps:
                    st = AvailabilityStatus.NO_WORD_TIMESTAMPS
                    lbl = AvailabilityStatus.label(st)
                    rsn = "No word-level timestamps — cannot map words to speakers."
                    sel = False
                elif not caps.is_local and not allowed:
                    st = AvailabilityStatus.CONSENT_REQUIRED
                    lbl = AvailabilityStatus.label(st)
                    rsn = f"Audio sharing is OFF for {caps.display_name}. Enable in Providers & Keys."
                    sel = False
                elif av is not None:
                    st = av.status
                    lbl = av.label
                    rsn = av.reason
                    sel = st not in (
                        AvailabilityStatus.INVALID_KEY,
                        AvailabilityStatus.NOT_AVAILABLE,
                        AvailabilityStatus.QUOTA_EXCEEDED,
                        AvailabilityStatus.RETIRED,
                        AvailabilityStatus.NO_WORD_TIMESTAMPS,
                        AvailabilityStatus.NEEDS_API_KEY,
                        AvailabilityStatus.CONSENT_REQUIRED,
                    )
                else:
                    st = AvailabilityStatus.AVAILABLE if caps.is_local else (
                        AvailabilityStatus.NEEDS_API_KEY if not ks.get_api_key(pid) else "unknown"
                    )
                    lbl = "Available (Offline)" if caps.is_local else (
                        AvailabilityStatus.label(AvailabilityStatus.NEEDS_API_KEY) if st == AvailabilityStatus.NEEDS_API_KEY else "Unchecked"
                    )
                    rsn = caps.data_retention_note if caps.is_local else "Click 'Check models' to verify."
                    sel = caps.is_local or (st != AvailabilityStatus.NEEDS_API_KEY)

                rows.append(
                    PickerRow(
                        qualified_id=qid,
                        provider_id=pid,
                        provider_name=caps.display_name,
                        model_id=m.id,
                        model_name=m.name,
                        price_per_min_usd=m.price_per_min_usd,
                        est_cost_usd=self.registry.estimate_cost(qid, duration_sec),
                        chunk_count=self.registry.estimate_chunks(qid, duration_sec),
                        chunk_info=self.registry.format_chunk_info(qid, duration_sec),
                        status=st,
                        status_label=lbl,
                        status_reason=rsn,
                        selectable=sel,
                        is_deprecated=m.is_deprecated,
                        supports_word_timestamps=m.supports_word_timestamps,
                    )
                )
        return rows

    def default_model(self, availability_map: Optional[Dict[str, AvailabilityResult]] = None) -> str:
        return self.registry.select_default_model(availability_map=availability_map)

    def format_price_label(self, price_per_min_usd: float) -> str:
        if price_per_min_usd <= 0.0:
            return "Free (local)"
        return f"${price_per_min_usd:.4f}/min"
