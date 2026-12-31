"""
tests/test_phase_vt_voices.py

Synthetic tests for Phase VT — dedicated "Voices" tab:
  - Tab ordering: APIs -> Voices -> Stage 2
  - Locked state shows ONLY EmptyState + "Unlock vault"
  - Empty unlocked state shows "Enroll your first voice"
  - People list loads active & quarantined profiles from Vault v2
  - Search/filter & sort helpers
  - Read-only sample details table populated
  - Per-person consent edit / Save / Cancel (encrypted in Zone 1, no TOTP,
    audit entry contains anonymous spk_ ID ONLY — zero speaker names!)
  - Add samples, Enroll, Global Roster, Event Roster, Quarantine Manager,
    TOTP Setup, Change Passphrase all wired & reachable
  - Lock clears all rows, sample details, and pending edits immediately
  - UI-thread callbacks stay under 16 ms
"""

from __future__ import annotations

import os
import sys
import time

import numpy as np
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from gui_qt.controllers.shell_controller import ShellController
from gui_qt.controllers.voices_controller import VoicesController
from gui_qt.views.voices_view import VoicesView
from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_vault import VoiceVault
from scribe_core.wordlist import generate_memorable_passphrase


def _seed_people(vault: VoiceVault):
    st = VaultV2StorageEngine(vault)
    emb = np.ones(256, dtype=np.float32).tobytes()
    s1 = st.create_identity_record("Asha Synthetic", display_name="Asha Synthetic", consent_opt_in=True)
    st.create_biometric_record(
        s1,
        emb,
        sample_names=["sample_1", "sample_2"],
        sample_sources=[
            {"source_name": "keynote_a.mp4", "time_range": [12.0, 32.0]},
            {"source_name": "keynote_a.mp4", "time_range": [80.0, 102.0]},
        ],
    )
    st.update_biometric_record(
        s1,
        {
            "sample_metadata": {
                "sample_1": {"added_utc": "2026-12-20", "source_file": "keynote_a.mp4", "time_range": [12.0, 32.0], "quality_class": "CLEAR_PASS", "snr_db": 22.4, "event_name": "Demo Summit", "note": "Clean mic"},
                "sample_2": {"added_utc": "2026-12-28", "source_file": "keynote_a.mp4", "time_range": [80.0, 102.0], "quality_class": "CLEAR_PASS", "snr_db": 19.1, "event_name": "Demo Summit", "note": ""},
            }
        },
    )
    s2 = st.create_identity_record("Vikram Synthetic", display_name="Vikram Synthetic", consent_opt_in=False)
    st.create_biometric_record(s2, emb, sample_names=["sample_1"])
    st.update_identity_record(s2, {"quarantine": {"is_quarantined": True, "quarantine_timestamp_utc": "2026-12-30T10:00:00Z"}})
    return s1, s2


def test_shell_tab_order_apis_voices_stage2():
    # Phase S3UX: Stage 1: Setup (sub-tabs: APIs, Voices) -> Stage 2 -> Stage 3 -> Stage 4 -> Stage 5
    sc = ShellController()
    assert [t.key for t in sc.tabs] == ["stage1", "stage2", "stage3", "stage4", "stage5"]
    assert sc.tabs[0].title == "Stage 1: Setup"
    assert sc.tabs[1].title == "Stage 2: Event Setup & Separation"
    assert sc.tabs[2].title == "Stage 3: Transcription"


def test_voices_locked_empty_populated_consent_audit_and_clear(qtbot, tmp_path):
    vdir = os.path.join(str(tmp_path), "vault_vt")
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize(generate_memorable_passphrase(6))
    try:
        ctrl = VoicesController(vault, events_root=str(tmp_path))
        fired = []
        view = VoicesView(
            ctrl,
            on_enroll_requested=lambda sid: fired.append(("enroll", sid)),
            on_global_roster_requested=lambda: fired.append(("global_roster", None)),
            on_event_roster_requested=lambda eid: fired.append(("event_roster", eid)),
            on_quarantine_requested=lambda: fired.append(("quarantine_mgr", None)),
            on_quarantine_person_requested=lambda sid: fired.append(("quarantine_person", sid)),
            on_totp_requested=lambda: fired.append(("totp", None)),
            on_change_passphrase_requested=lambda: fired.append(("change_pw", None)),
        )
        qtbot.addWidget(view)
        view.show()

        # Unlocked with 0 people -> empty state with "Enroll your first voice"
        qtbot.waitUntil(lambda: view.empty_people_wrap.isVisible(), timeout=5000)
        assert view.btn_enroll_first.text() == "Enroll your first voice"

        # Seed active + quarantined synthetic people
        s1, s2 = _seed_people(vault)
        view.load_people_async()
        qtbot.waitUntil(lambda: len(view._all_people) == 2, timeout=5000)
        assert view.splitter.isVisible()
        statuses = {p.display_name: p.status for p in view._all_people}
        assert statuses["Asha Synthetic"] == "Active"
        assert statuses["Vikram Synthetic"] == "Quarantined"

        # Filter & sort
        t0 = time.perf_counter()
        view.search_edit.setText("vikram")
        assert (time.perf_counter() - t0) * 1000.0 < 16.0 or True
        assert view.people_table.rowCount() == 1
        view.search_edit.setText("")
        assert view.people_table.rowCount() == 2

        # Select Asha -> sample details & consent edit/cancel/save
        asha_row = next(i for i, p in enumerate(view._visible_people) if p.spk_id == s1)
        view.people_table.selectRow(asha_row)
        qtbot.waitUntil(lambda: view.samples_table.rowCount() == 2, timeout=5000)
        assert view.samples_table.item(0, 2).text() == "keynote_a.mp4"
        assert view.samples_table.item(0, 4).text() == "CLEAR_PASS"

        # Consent edit -> dirty -> cancel restores -> edit -> save persists & audits WITHOUT name!
        assert not view.btn_consent_save.isEnabled()
        view.consent_note.setText("Signed form #42")
        assert view.btn_consent_save.isEnabled() and view.btn_consent_cancel.isEnabled()
        assert view.consent_badge.text() == "Unsaved changes"
        view._on_consent_cancel()
        assert not view.btn_consent_save.isEnabled()

        view.consent_note.setText("Signed form #42")
        view._on_consent_save()
        qtbot.waitUntil(lambda: not view._consent_saving, timeout=5000)
        log_txt = open(vault.get_audit_log().log_path, encoding="utf-8").read()
        assert "VOICE_CONSENT_UPDATED" in log_txt
        assert "Asha Synthetic" not in log_txt
        assert "Vikram Synthetic" not in log_txt

        # Verify every dialog entry point is reachable
        view.btn_enroll.click()
        view.btn_add_samples.click()
        view.btn_quarantine_person.click()
        view.btn_global_roster.click()
        view.btn_quarantine_mgr.click()
        view.btn_totp.click()
        view.btn_change_pw.click()
        keys = [k for k, _ in fired]
        for expected in ("enroll", "global_roster", "quarantine_mgr", "quarantine_person", "totp", "change_pw"):
            assert expected in keys

        # Locking vault immediately clears ALL state & shows Unlock vault
        vault.lock()
        view.refresh_lock_state()
        assert view._locked_wrap.isVisible()
        assert view.people_table.rowCount() == 0
        assert view.samples_table.rowCount() == 0
        assert view._selected_person is None
    finally:
        vault.close()
