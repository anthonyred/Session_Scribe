"""
gui_qt/controllers/apis_controller.py

Pure-Python controller (ZERO Qt imports) for the Qt "APIs" tab:
  - Vault-protected provider keys via ProvidersVaultZone
  - 6-digit preview PIN setup / verify / change (with passphrase, no TOTP)
  - Preview formatting (<= 6 chars) and persisted wrong-PIN throttle
  - Import from Build\\.env or legacy DPAPI store (never modifies sources)
  - Consent (OFF by default), default model for new events, ordered fallback
  - Async events-root scanning & manifest-only per-event provider assignment
  - Live free-first availability checks & dynamic model lists
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from scribe_core.stt_providers import (
    AvailabilityResult,
    AvailabilityStatus,
    LOCAL_FALLBACK_MODEL_ID,
    ProviderKeyStore,
    ProvidersVaultZone,
    STTProviderRegistry,
    get_event_provider_config,
    get_provider_registry,
    mask_api_keys,
    parse_qualified_model_id,
    qualify_model_id,
)
from scribe_core.vault_crypto import zero_buffer

DEFAULT_EVENTS_ROOT = r"D:\Events"


@dataclass
class ProviderCardData:
    provider_id: str
    display_name: str
    requires_key: bool
    is_local: bool
    is_grpc: bool
    key_source: str              # "vault" | "env" | "dpapi" | "none"
    key_source_label: str
    can_import: bool
    has_vault_key: bool
    added_utc: str
    allowed: bool
    endpoint: str
    data_retention_note: str
    data_retention_url: str
    keys_console_url: str
    price_range_label: str
    models: List[Dict[str, Any]] = field(default_factory=list)
    status: str = ""
    status_label: str = "Unchecked"
    status_reason: str = ""


@dataclass
class EventAssignmentRow:
    event_name: str
    event_root: str
    has_manifest: bool
    primary_provider_id: str = ""
    primary_model_id: str = ""
    primary_label: str = "Default (Local Whisper)"
    fallback_order: List[str] = field(default_factory=list)
    status: str = ""
    status_label: str = "—"


KEY_SOURCE_LABELS: Dict[str, str] = {
    "vault": "In vault (protected)",
    "env": "In .env (not protected)",
    "dpapi": "In Windows key file (not protected)",
    "none": "No key",
}


class APIsController:
    """Zero-Qt orchestration backing the APIs & Providers screen."""

    def __init__(
        self,
        vault: Any,
        registry: Optional[STTProviderRegistry] = None,
        fallback_keystore: Optional[ProviderKeyStore] = None,
        events_root: str = DEFAULT_EVENTS_ROOT,
        clock_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.vault = vault
        self.registry = registry or get_provider_registry()
        self.fallback_keystore = fallback_keystore or self.registry.keystore
        self.zone = ProvidersVaultZone(
            vault=vault,
            fallback_keystore=self.fallback_keystore,
            clock_fn=clock_fn,
        )
        self.events_root = events_root

    def is_vault_unlocked(self) -> bool:
        return bool(self.vault is not None and self.vault.is_unlocked())

    def is_pin_set(self) -> bool:
        if not self.is_vault_unlocked():
            return False
        return self.zone.is_pin_set()

    def pin_lockout_remaining_sec(self) -> int:
        if not self.is_vault_unlocked():
            return 0
        return self.zone.get_pin_lockout_remaining_sec()

    # -- PIN actions (run in AsyncTask workers) --
    def worker_set_pin(self, _emit, _token, pin: str) -> Tuple[bool, str]:
        return self.zone.set_pin(pin)

    def worker_change_pin(self, _emit, _token, vault_passphrase: str, new_pin: str) -> Tuple[bool, str]:
        return self.zone.change_pin(vault_passphrase, new_pin)

    def worker_reveal_preview(self, _emit, _token, provider_id: str, pin: str) -> Tuple[bool, str, str, int]:
        return self.zone.reveal_key_preview(provider_id, pin)

    # -- Vault key actions (run in AsyncTask workers) --
    def worker_save_key(self, _emit, _token, provider_id: str, api_key: str, label: str = "") -> Tuple[bool, str]:
        self.zone.set_api_key(provider_id, api_key, label=label)
        self.registry.availability.clear()
        return True, f"Saved {provider_id} API key inside the encrypted vault."

    def worker_remove_key(self, _emit, _token, provider_id: str) -> Tuple[bool, str]:
        removed = self.zone.remove_api_key(provider_id)
        self.registry.availability.clear()
        if removed:
            return True, f"Removed {provider_id} key from the vault."
        return False, f"No {provider_id} key is stored in the vault."

    def worker_import_fallback(self, _emit, _token, provider_id: str) -> Tuple[bool, str]:
        ok, msg = self.zone.import_from_fallback(provider_id)
        self.registry.availability.clear()
        return ok, msg

    # -- Consent / Defaults / Fallback --
    def set_provider_allowed(self, provider_id: str, allowed: bool) -> None:
        self.zone.set_provider_allowed(provider_id, allowed)
        self.registry.availability.clear()

    def is_provider_allowed(self, provider_id: str) -> bool:
        return self.zone.is_provider_allowed(provider_id)

    def get_provider_endpoint(self, provider_id: str) -> str:
        return self.zone.get_provider_endpoint(provider_id)

    def set_provider_endpoint(self, provider_id: str, endpoint: str) -> None:
        self.zone.set_provider_endpoint(provider_id, endpoint)
        prov = self.registry.get_provider(provider_id)
        if prov is not None and hasattr(prov, "_base_url_override"):
            prov._base_url_override = (endpoint or "").strip().rstrip("/")
        self.registry.availability.clear()

    def is_card_dirty(
        self,
        saved_allowed: bool,
        saved_endpoint: str,
        curr_key_text: str,
        curr_allowed: bool,
        curr_endpoint: str,
    ) -> bool:
        """Pure diff check determining whether a provider card has unsaved edits."""
        if (curr_key_text or "").strip():
            return True
        if bool(curr_allowed) != bool(saved_allowed):
            return True
        if (curr_endpoint or "").strip().rstrip("/") != (saved_endpoint or "").strip().rstrip("/"):
            return True
        return False

    def is_fallback_dirty(
        self,
        saved_default: str,
        saved_fallback: Sequence[str],
        curr_default: str,
        curr_fallback: Sequence[str],
    ) -> bool:
        return (curr_default or "").strip() != (saved_default or "").strip() or list(curr_fallback) != list(saved_fallback)

    def worker_save_provider_changes(
        self,
        emit_progress,
        _token,
        provider_id: str,
        new_key: str,
        allowed: bool,
        endpoint: str,
        saved_allowed: bool,
        saved_endpoint: str,
        key_editor_open: bool = False,
    ) -> Tuple[bool, str, bool]:
        """
        Atomically persist ONLY changed fields for one provider card inside the vault.
        Audit entries (PROVIDER_KEY_ADDED / REPLACED) fire ONLY when Save succeeds.
        Returns (ok, message, key_was_saved).
        """
        if not self.is_vault_unlocked():
            return False, "Vault is locked — changes cannot be saved.", False
        clean_key = (new_key or "").strip()
        if key_editor_open and not clean_key and bool(allowed) == bool(saved_allowed) and (endpoint or "").strip() == (saved_endpoint or "").strip():
            return False, "API key cannot be empty.", False

        emit_progress(35, f"Saving {provider_id} settings...")
        key_saved = False
        if clean_key:
            self.zone.set_api_key(provider_id, clean_key)
            key_saved = True
        if bool(allowed) != bool(saved_allowed):
            self.zone.set_provider_allowed(provider_id, bool(allowed))
        if (endpoint or "").strip().rstrip("/") != (saved_endpoint or "").strip().rstrip("/"):
            self.zone.set_provider_endpoint(provider_id, (endpoint or "").strip())
            prov = self.registry.get_provider(provider_id)
            if prov is not None and hasattr(prov, "_base_url_override"):
                prov._base_url_override = (endpoint or "").strip().rstrip("/")
        self.registry.availability.clear()
        emit_progress(100, "Saved")
        return True, f"Saved {provider_id} settings.", key_saved

    def worker_save_fallback_settings(
        self,
        emit_progress,
        _token,
        default_model: str,
        fallback_order: Sequence[str],
    ) -> Tuple[bool, str]:
        if not self.is_vault_unlocked():
            return False, "Vault is locked — changes cannot be saved."
        emit_progress(40, "Saving default & fallback order...")
        if default_model:
            self.zone.set_default_model(default_model)
        self.zone.set_fallback_order(fallback_order)
        emit_progress(100, "Saved")
        return True, "Saved default model and fallback order."

    def get_default_model(self) -> str:
        return self.zone.get_default_model() or self.registry.select_default_model()

    def set_default_model(self, qualified_id: str) -> None:
        self.zone.set_default_model(qualified_id)

    def get_fallback_order(self) -> List[str]:
        return self.zone.get_fallback_order()

    def set_fallback_order(self, order: Sequence[str]) -> List[str]:
        return self.zone.set_fallback_order(order)

    def list_selectable_models(self) -> List[Tuple[str, str]]:
        """Return [(qualified_id, display_label)] for non-retired, word-timestamp-capable models."""
        out: List[Tuple[str, str]] = []
        for prov, models in self.registry.list_models_grouped(include_retired=False):
            pid = prov.capabilities.provider_id
            for m in models:
                if not m.supports_word_timestamps:
                    continue
                if pid != "local" and not self.zone.is_provider_allowed(pid):
                    continue
                qid = qualify_model_id(pid, m.id)
                price = "Free" if m.price_per_min_usd <= 0 else f"${m.price_per_min_usd:.4f}/min"
                out.append((qid, f"{prov.capabilities.display_name} — {m.name} ({price})"))
        return out

    # -- Provider Cards Snapshot --
    def build_provider_cards(self, avail_map: Optional[Dict[str, AvailabilityResult]] = None) -> List[ProviderCardData]:
        amap = avail_map if avail_map is not None else self.registry.availability.get_all_cached()
        vault_meta = self.zone.list_vault_key_meta() if self.is_vault_unlocked() else {}
        cards: List[ProviderCardData] = []
        for prov in self.registry.list_providers():
            caps = prov.capabilities
            pid = caps.provider_id
            disc = self.registry.availability.get_discovered(pid)
            models = [m for m in (disc if disc is not None else prov.static_models()) if not m.is_retired]
            src = "none" if caps.is_local else self.zone.get_key_source(pid)
            allowed = True if caps.is_local else self.zone.is_provider_allowed(pid)
            endpoint = "" if caps.is_local else (self.zone.get_provider_endpoint(pid) or caps.base_url)

            prices = [m.price_per_min_usd for m in models if m.price_per_min_usd > 0]
            if caps.is_local or not prices:
                price_lbl = "Free (local)"
            elif len(prices) == 1 or min(prices) == max(prices):
                price_lbl = f"${prices[0]:.4f}/min"
            else:
                price_lbl = f"${min(prices):.4f}–${max(prices):.4f}/min"

            # Summarize card live status from primary model
            m_dicts: List[Dict[str, Any]] = []
            primary_av: Optional[AvailabilityResult] = None
            for m in models:
                qid = qualify_model_id(pid, m.id)
                av = amap.get(qid)
                if av is not None and primary_av is None and m.supports_word_timestamps:
                    primary_av = av
                m_dicts.append({
                    "id": m.id,
                    "qualified_id": qid,
                    "name": m.name,
                    "price_per_min_usd": m.price_per_min_usd,
                    "supports_word_timestamps": m.supports_word_timestamps,
                    "is_deprecated": m.is_deprecated,
                    "is_discovered": m.is_discovered,
                    "status": av.status if av else "",
                    "status_label": av.label if av else ("Available" if caps.is_local else "Unchecked"),
                })

            if caps.is_local:
                st, st_lbl, st_rsn = AvailabilityStatus.AVAILABLE, "Available (Offline)", caps.data_retention_note
            elif not allowed:
                st, st_lbl, st_rsn = AvailabilityStatus.CONSENT_REQUIRED, AvailabilityStatus.label(AvailabilityStatus.CONSENT_REQUIRED), f"Audio sharing is OFF for {caps.display_name}."
            elif src == "none":
                st, st_lbl, st_rsn = AvailabilityStatus.NEEDS_API_KEY, AvailabilityStatus.label(AvailabilityStatus.NEEDS_API_KEY), f"Add your {caps.display_name} API key."
            elif primary_av is not None:
                st, st_lbl, st_rsn = primary_av.status, primary_av.label, primary_av.reason
            else:
                st, st_lbl, st_rsn = "", "Unchecked", "Click 'Check all' or 'Test' to verify."

            cards.append(
                ProviderCardData(
                    provider_id=pid,
                    display_name=caps.display_name,
                    requires_key=caps.requires_key,
                    is_local=caps.is_local,
                    is_grpc=caps.is_grpc,
                    key_source=src,
                    key_source_label=KEY_SOURCE_LABELS.get(src, "No key"),
                    can_import=(src in ("env", "dpapi")),
                    has_vault_key=(pid in vault_meta),
                    added_utc=vault_meta.get(pid, {}).get("added_utc", ""),
                    allowed=allowed,
                    endpoint=endpoint,
                    data_retention_note=caps.data_retention_note,
                    data_retention_url=caps.data_retention_url,
                    keys_console_url=caps.keys_console_url,
                    price_range_label=price_lbl,
                    models=m_dicts,
                    status=st,
                    status_label=st_lbl,
                    status_reason=st_rsn,
                )
            )
        return cards

    # -- Live Probes (run in AsyncTask workers) --
    def worker_test_provider(self, emit_progress, _token, provider_id: str, deep: bool = False) -> AvailabilityResult:
        prov = self.registry.get_provider(provider_id)
        if prov is None:
            return AvailabilityResult(provider_id, "", AvailabilityStatus.NOT_AVAILABLE, reason="Unknown provider.")
        emit_progress(30, f"Testing {prov.capabilities.display_name}...")
        buf, _src = self.zone.get_api_key_bytearray(provider_id) if prov.capabilities.requires_key else (bytearray(), "none")
        try:
            key = buf.decode("utf-8")
            # Discover real models on free probe endpoints when possible
            if prov.capabilities.supports_free_probe and prov.capabilities.requires_key and key:
                try:
                    disc = prov.list_models(key)
                    if disc:
                        self.registry.availability.set_discovered(provider_id, disc)
                except Exception:
                    pass
            res = prov.check_availability(
                key,
                deep=deep,
                status_callback=lambda msg: emit_progress(60, mask_api_keys(msg, (key,))),
            )
            res.reason = mask_api_keys(res.reason, (key,))
            # Store against primary model in availability cache
            primary_m = next((m for m in prov.static_models() if not m.is_retired and m.supports_word_timestamps), None)
            if primary_m:
                self.registry.availability.put(qualify_model_id(provider_id, primary_m.id), res)
            emit_progress(100, res.label)
            return res
        finally:
            zero_buffer(buf)

    def worker_check_all(self, emit_progress, _token, force: bool = True) -> Tuple[Dict[str, AvailabilityResult], str]:
        emit_progress(20, "Checking all providers...")
        out: Dict[str, AvailabilityResult] = {}
        for prov in self.registry.list_providers():
            caps = prov.capabilities
            pid = caps.provider_id
            buf, _src = self.zone.get_api_key_bytearray(pid) if caps.requires_key else (bytearray(), "none")
            try:
                key = buf.decode("utf-8")
                allowed = True if caps.is_local else self.zone.is_provider_allowed(pid)
                if caps.supports_free_probe and caps.requires_key and key and (force or self.registry.availability.get_discovered(pid) is None):
                    try:
                        disc = prov.list_models(key)
                        if disc:
                            self.registry.availability.set_discovered(pid, disc)
                    except Exception:
                        pass
                models = [m for m in (self.registry.availability.get_discovered(pid) or prov.static_models()) if not m.is_retired]
                dg_probe: Optional[AvailabilityResult] = None
                for m in models:
                    qid = qualify_model_id(pid, m.id)
                    if not m.supports_word_timestamps:
                        res = AvailabilityResult(pid, m.id, AvailabilityStatus.NO_WORD_TIMESTAMPS, reason="No word timestamps.")
                    elif not caps.is_local and not allowed:
                        res = AvailabilityResult(pid, m.id, AvailabilityStatus.CONSENT_REQUIRED, reason="Audio sharing is OFF.")
                    elif not force and self.registry.availability.get_cached(qid) is not None:
                        res = self.registry.availability.get_cached(qid)  # type: ignore[assignment]
                    elif pid == "deepgram":
                        if dg_probe is None:
                            dg_probe = prov.check_availability(key, model_id=m.id, deep=False)
                        res = AvailabilityResult(pid, m.id, dg_probe.status, reason=dg_probe.reason, latency_ms=dg_probe.latency_ms, error_code=dg_probe.error_code)
                    else:
                        res = prov.check_availability(key, model_id=m.id, deep=False)
                    self.registry.availability.put(qid, res)
                    out[qid] = res
            finally:
                zero_buffer(buf)
        last = self.registry.availability.last_checked
        emit_progress(100, f"Last checked {last}" if last else "Done")
        return out, last

    # -- Events Assignment Panel (async scan, manifest names only) --
    def worker_scan_events(self, emit_progress, _token, events_root: Optional[str] = None) -> List[EventAssignmentRow]:
        root = events_root or self.events_root
        emit_progress(30, "Scanning events folder...")
        rows: List[EventAssignmentRow] = []
        if not root or not os.path.isdir(root):
            emit_progress(100, "Events folder not found.")
            return rows

        amap = self.registry.availability.get_all_cached()
        for entry in sorted(os.listdir(root)):
            if entry.startswith("_") or entry.startswith("."):
                continue
            ev_path = os.path.join(root, entry)
            if not os.path.isdir(ev_path):
                continue
            mpath = os.path.join(ev_path, "scribe", "manifest.json")
            has_manifest = os.path.isfile(mpath)
            if not has_manifest:
                rows.append(
                    EventAssignmentRow(
                        event_name=entry,
                        event_root=ev_path,
                        has_manifest=False,
                        primary_label="Save the manifest in Stage 2 first",
                        status_label="—",
                    )
                )
                continue
            cfg = get_event_provider_config(ev_path)
            if cfg is not None:
                pid = cfg["provider_id"]
                mid = cfg["model_id"]
                qid = qualify_model_id(pid, mid)
                fb = cfg["fallback_order"]
                av = amap.get(qid)
                st = av.status if av else (AvailabilityStatus.AVAILABLE if pid == "local" else "")
                st_lbl = av.label if av else ("Available (Offline)" if pid == "local" else "Unchecked")
                rows.append(
                    EventAssignmentRow(
                        event_name=entry,
                        event_root=ev_path,
                        has_manifest=True,
                        primary_provider_id=pid,
                        primary_model_id=mid,
                        primary_label=f"{pid}: {mid}",
                        fallback_order=fb,
                        status=st,
                        status_label=st_lbl,
                    )
                )
            else:
                def_q = self.get_default_model()
                pid, mid = parse_qualified_model_id(def_q)
                rows.append(
                    EventAssignmentRow(
                        event_name=entry,
                        event_root=ev_path,
                        has_manifest=True,
                        primary_provider_id=pid,
                        primary_model_id=mid,
                        primary_label=f"Default ({def_q})",
                        fallback_order=self.get_fallback_order(),
                        status_label="Default",
                    )
                )
        emit_progress(100, f"Found {len(rows)} event(s).")
        return rows

    def worker_assign_event_provider(
        self,
        _emit,
        _token,
        event_root: str,
        qualified_model_id: str,
        fallback_order: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        pid, mid = parse_qualified_model_id(qualified_model_id)
        return self.zone.set_event_provider_config(
            event_root=event_root,
            provider_id=pid,
            model_id=mid,
            fallback_order=fallback_order,
        )

    def resolve_event_model_with_fallback(self, event_root: str) -> Tuple[str, str]:
        """
        Return (chosen_qualified_model_id, notice_message) for Stage 3 preselection.
        Respects event manifest choice, falls back along allowed order if unavailable.
        """
        cfg = get_event_provider_config(event_root)
        if cfg is None:
            def_q = self.get_default_model()
            return def_q, ""
        pid = cfg["provider_id"]
        mid = cfg["model_id"]
        primary_q = qualify_model_id(pid, mid)
        amap = self.registry.availability.get_all_cached()
        av = amap.get(primary_q)
        allowed = (pid == "local") or self.zone.is_provider_allowed(pid)
        if allowed and (av is None or av.status in (AvailabilityStatus.AVAILABLE, AvailabilityStatus.TIMEOUT, AvailabilityStatus.RATE_LIMITED)):
            return primary_q, ""

        # Try allowed fallback order
        for cand in (cfg.get("fallback_order") or self.get_fallback_order()):
            cpid, _cmid = parse_qualified_model_id(cand)
            if cpid != "local" and not self.zone.is_provider_allowed(cpid):
                continue
            cav = amap.get(cand)
            if cpid == "local" or (cav is not None and cav.status == AvailabilityStatus.AVAILABLE):
                return cand, f"Event default '{primary_q}' is unavailable; using fallback '{cand}'."
        return LOCAL_FALLBACK_MODEL_ID, f"Event default '{primary_q}' is unavailable; using offline '{LOCAL_FALLBACK_MODEL_ID}'."
