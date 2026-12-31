"""
gui_qt/controllers/voices_controller.py

Pure-Python controller (ZERO Qt imports) for the Qt "Voices" tab (Phase VT):
  - Lists active and quarantined Vault v2 profiles (display names shown in local
    UI ONLY — NEVER logged, never written to plaintext files, never sent externally).
  - Loads read-only per-sample metadata (date, source file, time range, quality,
    SNR, event, note).
  - Editable per-person consent (Not recorded / Confirmed on <date> + short note)
    saved inside encrypted Zone 1 without TOTP, with Save/Cancel dirty checking.
  - Pure search/filter and sorting helpers.
  - Async events scan so Event Roster dialog picks an event from D:\\Events.
  - Keyed-HMAC audit log entries contain anonymous spk_ IDs and counts only
    (zero names, zero embeddings).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_vault import VoiceVault

DEFAULT_EVENTS_ROOT = r"D:\Events"


@dataclass
class PersonRow:
    spk_id: str
    display_name: str
    sample_count: int
    last_sample_date: str
    status: str                  # "Active" | "Quarantined"
    is_quarantined: bool
    consent_confirmed: bool
    consent_date: str
    consent_note: str
    roles: List[str]

    @property
    def consent_label(self) -> str:
        if self.consent_confirmed:
            d = self.consent_date[:10] if self.consent_date else "recorded"
            return f"Confirmed on {d}"
        return "Not recorded"


@dataclass
class SampleDetail:
    name: str
    date_added: str = "—"
    source_file: str = "—"
    time_range: str = "—"
    quality_class: str = "—"
    snr_db: str = "—"
    event_name: str = "—"
    note: str = ""


class VoicesController:
    """Zero-Qt orchestration backing the Voices tab."""

    def __init__(self, vault: VoiceVault, events_root: str = DEFAULT_EVENTS_ROOT) -> None:
        self.vault = vault
        self.storage = VaultV2StorageEngine(vault)
        self.events_root = events_root

    def is_vault_unlocked(self) -> bool:
        return bool(self.vault is not None and self.vault.is_unlocked())

    def _audit(self, action: str, target_id: str, details: Optional[Dict[str, Any]] = None) -> None:
        try:
            audit_key = self.vault._hierarchy.get_audit_mac_key()
            self.vault.get_audit_log().append_entry(
                audit_key=audit_key,
                action=action,
                target_id=target_id if target_id.startswith("spk_") else "SYSTEM",
                details=details or {},
            )
        except Exception:
            pass

    @staticmethod
    def filter_and_sort_people(
        rows: Sequence[PersonRow],
        query: str = "",
        sort_by: str = "name",
        descending: bool = False,
    ) -> List[PersonRow]:
        q = (query or "").strip().lower()
        filtered = [
            r for r in rows
            if not q or q in r.display_name.lower() or q in r.status.lower() or q in r.consent_label.lower()
        ]
        key_map = {
            "name": lambda r: r.display_name.lower(),
            "samples": lambda r: r.sample_count,
            "last_sample": lambda r: r.last_sample_date or "",
            "status": lambda r: r.status.lower(),
        }
        fn = key_map.get(sort_by, key_map["name"])
        return sorted(filtered, key=fn, reverse=descending)

    @staticmethod
    def is_consent_dirty(saved: PersonRow, confirmed: bool, date_str: str, note: str) -> bool:
        return (
            bool(confirmed) != bool(saved.consent_confirmed)
            or (date_str or "").strip() != (saved.consent_date or "").strip()
            or (note or "").strip() != (saved.consent_note or "").strip()
        )

    def worker_load_people(self, emit_progress: Callable[[int, str], None], _token: Any) -> List[PersonRow]:
        if not self.is_vault_unlocked():
            return []
        emit_progress(25, "Reading enrolled profiles from Vault v2...")
        ids = self.storage.list_identity_ids(include_quarantined=True)
        out: List[PersonRow] = []
        for spk_id in ids:
            try:
                id_rec = self.storage.read_identity_record(spk_id)
            except Exception:
                continue
            name = str(id_rec.get("display_name") or id_rec.get("full_name") or id_rec.get("name") or spk_id)
            is_q = bool(id_rec.get("quarantine", {}).get("is_quarantined", False))
            consent = id_rec.get("consent") if isinstance(id_rec.get("consent"), dict) else {}
            c_ok = bool(consent.get("opt_in", False))
            c_date = str(consent.get("consent_timestamp_utc") or "")[:10]
            c_note = str(consent.get("note") or "")
            roles = [str(x) for x in (id_rec.get("roles") or ["Speaker"])]

            sample_count = 0
            last_date = ""
            try:
                bio_meta, _ = self.storage.read_biometric_record(spk_id)
                names = bio_meta.get("sample_names") or []
                sample_count = len(names)
                meta_map = bio_meta.get("sample_metadata") or {}
                dates: List[str] = []
                if isinstance(meta_map, dict):
                    for m in meta_map.values():
                        if isinstance(m, dict) and m.get("added_utc"):
                            dates.append(str(m["added_utc"])[:10])
                elif isinstance(meta_map, list):
                    for m in meta_map:
                        if isinstance(m, dict) and m.get("added_utc"):
                            dates.append(str(m["added_utc"])[:10])
                last_date = max(dates) if dates else str(bio_meta.get("updated_utc") or "")[:10]
            except Exception:
                pass

            out.append(
                PersonRow(
                    spk_id=spk_id,
                    display_name=name,
                    sample_count=sample_count,
                    last_sample_date=last_date,
                    status="Quarantined" if is_q else "Active",
                    is_quarantined=is_q,
                    consent_confirmed=c_ok,
                    consent_date=c_date,
                    consent_note=c_note,
                    roles=roles,
                )
            )
        emit_progress(100, f"Loaded {len(out)} profile(s).")
        return out

    def worker_load_person_samples(
        self,
        emit_progress: Callable[[int, str], None],
        _token: Any,
        spk_id: str,
    ) -> List[SampleDetail]:
        if not self.is_vault_unlocked() or not spk_id:
            return []
        emit_progress(40, "Loading sample details...")
        try:
            bio_meta, _ = self.storage.read_biometric_record(spk_id)
        except Exception:
            return []
        sample_names = bio_meta.get("sample_names") or []
        sources = bio_meta.get("sample_sources") or []
        meta_raw = bio_meta.get("sample_metadata") or {}
        out: List[SampleDetail] = []
        for idx, sname in enumerate(sample_names):
            m: Dict[str, Any] = {}
            if isinstance(meta_raw, dict):
                m = meta_raw.get(sname, {}) if isinstance(meta_raw.get(sname), dict) else {}
            elif isinstance(meta_raw, list) and idx < len(meta_raw) and isinstance(meta_raw[idx], dict):
                m = meta_raw[idx]
            src_info = sources[idx] if idx < len(sources) and isinstance(sources[idx], dict) else {}
            tr = m.get("time_range") or src_info.get("time_range")
            tr_txt = f"{tr[0]:.1f}s – {tr[1]:.1f}s" if isinstance(tr, (list, tuple)) and len(tr) == 2 else "—"
            snr_val = m.get("snr_db")
            snr_txt = f"{float(snr_val):.1f} dB" if snr_val is not None else "—"
            out.append(
                SampleDetail(
                    name=str(sname),
                    date_added=str(m.get("added_utc") or m.get("date_added") or "—")[:10],
                    source_file=str(m.get("source_file") or src_info.get("source_name") or src_info.get("source_file") or "—"),
                    time_range=tr_txt,
                    quality_class=str(m.get("quality_class") or "—"),
                    snr_db=snr_txt,
                    event_name=str(m.get("event_name") or m.get("event") or "—"),
                    note=str(m.get("note") or ""),
                )
            )
        emit_progress(100, f"Loaded {len(out)} sample(s).")
        return out

    def worker_save_consent(
        self,
        emit_progress: Callable[[int, str], None],
        _token: Any,
        spk_id: str,
        confirmed: bool,
        consent_date: str,
        note: str,
    ) -> Tuple[bool, str]:
        if not self.is_vault_unlocked():
            return False, "Vault is locked."
        emit_progress(40, "Saving consent record into Vault v2...")
        try:
            rec = self.storage.read_identity_record(spk_id)
            consent = dict(rec.get("consent") or {})
            date_clean = (consent_date or "").strip() or (datetime.now(timezone.utc).strftime("%Y-%m-%d") if confirmed else "")
            consent["opt_in"] = bool(confirmed)
            consent["consent_timestamp_utc"] = date_clean if confirmed else ""
            consent["note"] = (note or "").strip()
            self.storage.update_identity_record(spk_id, {"consent": consent})
            self._audit("VOICE_CONSENT_UPDATED", spk_id, {"confirmed": bool(confirmed)})
            emit_progress(100, "Consent saved.")
            return True, "Consent saved inside the encrypted vault."
        except Exception as exc:
            return False, f"Failed to save consent: {exc}"

    def worker_scan_events(self, emit_progress: Callable[[int, str], None], _token: Any, events_root: Optional[str] = None) -> List[Tuple[str, str]]:
        """Return [(event_name, event_id)] for events that have a saved manifest."""
        root = events_root or self.events_root
        emit_progress(40, "Scanning events...")
        out: List[Tuple[str, str]] = []
        if not root or not os.path.isdir(root):
            return out
        for entry in sorted(os.listdir(root)):
            if entry.startswith("_") or entry.startswith("."):
                continue
            mpath = os.path.join(root, entry, "scribe", "manifest.json")
            if os.path.isfile(mpath):
                try:
                    data = json.load(open(mpath, "r", encoding="utf-8"))
                    eid = str(data.get("event_id") or data.get("manifest_uuid") or entry)
                    out.append((entry, eid))
                except Exception:
                    continue
        emit_progress(100, f"Found {len(out)} event(s).")
        return out
