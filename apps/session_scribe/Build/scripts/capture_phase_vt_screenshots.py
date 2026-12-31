"""
scripts/capture_phase_vt_screenshots.py

Captures offscreen light & dark screenshots for Phase VT (Voices tab) using
invented synthetic people ONLY (never real vault or D:\\Events) to:
  Docs/ui_migration/qvt_screenshots/
"""

from __future__ import annotations

import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

_BUILD = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DOCS = os.path.join(os.path.dirname(_BUILD), "Docs")
if _BUILD not in sys.path:
    sys.path.insert(0, _BUILD)

_TMP = tempfile.mkdtemp(prefix="ss_qvt_shots_")
os.environ["SESSION_SCRIBE_DATA_DIR"] = _TMP
os.environ["LOCALAPPDATA"] = _TMP

import numpy as np
from PySide6.QtWidgets import QApplication

from gui_qt.controllers.voices_controller import VoicesController
from gui_qt.theme.manager import ThemeManager
from gui_qt.views.voices_view import VoicesView
from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_vault import VoiceVault
from scribe_core.wordlist import generate_memorable_passphrase


def main() -> None:
    out_dir = os.path.join(_DOCS, "ui_migration", "qvt_screenshots")
    os.makedirs(out_dir, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    tm = ThemeManager(settings_path=os.path.join(_TMP, "ui.ini"))

    # Empty vault for empty screenshot
    v_empty = VoiceVault(keys_dir=os.path.join(_TMP, "v_empty"), time_cost=1, memory_cost=1024, parallelism=2)
    v_empty.initialize(generate_memorable_passphrase(6))

    # Populated vault with invented synthetic people
    v_pop = VoiceVault(keys_dir=os.path.join(_TMP, "v_pop"), time_cost=1, memory_cost=1024, parallelism=2)
    v_pop.initialize(generate_memorable_passphrase(6))
    st = VaultV2StorageEngine(v_pop)
    emb = np.ones(256, dtype=np.float32).tobytes()
    s1 = st.create_identity_record("Asha Sample", display_name="Asha Sample", consent_opt_in=True)
    st.create_biometric_record(s1, emb, sample_names=["sample_1", "sample_2", "sample_3"])
    st.update_biometric_record(
        s1,
        {
            "sample_metadata": {
                "sample_1": {"added_utc": "2026-12-18", "source_file": "demo_keynote.mp4", "time_range": [10.0, 32.0], "quality_class": "CLEAR_PASS", "snr_db": 23.2, "event_name": "Demo Event", "note": "Clear lapel mic"},
                "sample_2": {"added_utc": "2026-12-22", "source_file": "demo_keynote.mp4", "time_range": [95.0, 118.0], "quality_class": "CLEAR_PASS", "snr_db": 20.8, "event_name": "Demo Event", "note": ""},
                "sample_3": {"added_utc": "2026-12-29", "source_file": "demo_panel.mp4", "time_range": [44.0, 62.0], "quality_class": "BORDERLINE", "snr_db": 11.4, "event_name": "Demo Panel", "note": "Mild room reverb"},
            }
        },
    )
    s2 = st.create_identity_record("Rohan Example", display_name="Rohan Example", consent_opt_in=False)
    st.create_biometric_record(s2, emb, sample_names=["sample_1"])
    st.update_identity_record(s2, {"quarantine": {"is_quarantined": True, "quarantine_timestamp_utc": "2026-12-30T10:00:00Z"}})

    try:
        for mode in ("light", "dark"):
            tm.set_mode(mode, app=app)
            tm.set_text_scale(1.0, app=app)
            tm.apply(app)

            # Empty unlocked
            ve = VoicesView(VoicesController(v_empty, events_root=_TMP), theme_mode=mode)
            tm.apply(app, ve)
            ve._on_people_loaded([])
            ve.resize(1180, 720)
            ve.show()
            app.processEvents()
            ve.grab().save(os.path.join(out_dir, f"voices_empty_{mode}.png"))
            ve.close()

            # Populated + person detail + consent edit
            ctrl = VoicesController(v_pop, events_root=_TMP)
            vp = VoicesView(ctrl, theme_mode=mode)
            tm.apply(app, vp)
            rows = ctrl.worker_load_people(lambda *_: None, None)
            vp._on_people_loaded(rows)
            vp.resize(1240, 760)
            vp.show()
            app.processEvents()
            vp.grab().save(os.path.join(out_dir, f"voices_populated_{mode}.png"))

            asha_idx = next(i for i, p in enumerate(vp._visible_people) if p.spk_id == s1)
            vp.people_table.selectRow(asha_idx)
            samps = ctrl.worker_load_person_samples(lambda *_: None, None, s1)
            vp._populate_samples(samps)
            app.processEvents()
            vp.grab().save(os.path.join(out_dir, f"voices_person_detail_{mode}.png"))

            vp.consent_note.setText("Written consent archived locally")
            app.processEvents()
            vp.grab().save(os.path.join(out_dir, f"voices_consent_edit_{mode}.png"))
            vp.close()
    finally:
        v_empty.close()
        v_pop.close()
    print(f"Saved Phase VT screenshots to {out_dir}")


if __name__ == "__main__":
    main()
