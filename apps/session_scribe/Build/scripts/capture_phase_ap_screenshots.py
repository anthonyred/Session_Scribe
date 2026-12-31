"""
scripts/capture_phase_ap_screenshots.py

Captures offscreen Qt screenshots (light & dark, FAKE keys only, isolated temp
dir — NEVER touches real vault, D:\\Events, or Build\\.env!) to:
  Docs/ui_migration/qap_screenshots/
"""

from __future__ import annotations

import json
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

_BUILD = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DOCS = os.path.join(os.path.dirname(_BUILD), "Docs")
if _BUILD not in sys.path:
    sys.path.insert(0, _BUILD)

_TMP = tempfile.mkdtemp(prefix="ss_qap_shots_")
os.environ["SESSION_SCRIBE_DATA_DIR"] = _TMP
os.environ["LOCALAPPDATA"] = _TMP

from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMessageBox, QVBoxLayout

from gui_qt.controllers.apis_controller import APIsController
from gui_qt.theme.manager import ThemeManager
from gui_qt.views.apis_view import APIsView, PinEntryDialog, PinSetupDialog
from scribe_core.stt_providers import AvailabilityResult, AvailabilityStatus, ProviderKeyStore, STTProviderRegistry
from scribe_core.voice_vault import VoiceVault
from scribe_core.wordlist import generate_memorable_passphrase


def main() -> None:
    out_dir = os.path.join(_DOCS, "ui_migration", "qap_screenshots")
    os.makedirs(out_dir, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    tm = ThemeManager()

    # Fake events folder
    ev_root = os.path.join(_TMP, "Events")
    ev1 = os.path.join(ev_root, "21.Oracle_Demo")
    ev2 = os.path.join(ev_root, "22.Unprepared_Clip")
    os.makedirs(os.path.join(ev1, "scribe"), exist_ok=True)
    os.makedirs(ev2, exist_ok=True)
    json.dump(
        {
            "manifest_uuid": "uuid-demo-01",
            "transcription_provider": {"provider_id": "groq", "model_id": "whisper-large-v3-turbo", "fallback_order": ["deepgram:nova-3", "whisper-large-v3-turbo"]},
        },
        open(os.path.join(ev1, "scribe", "manifest.json"), "w", encoding="utf-8"),
    )

    # Fake .env isolated in _TMP
    fake_proj = os.path.join(_TMP, "Build")
    os.makedirs(fake_proj, exist_ok=True)
    open(os.path.join(fake_proj, ".env"), "w", encoding="utf-8").write("OPENAI_API_KEY=sk-FAKEENV0000000000DEMO\n")

    ks = ProviderKeyStore(providers_dir=os.path.join(_TMP, "dpapi_fb"), project_root=fake_proj)
    vdir = os.path.join(_TMP, "vault")
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize(generate_memorable_passphrase(6))
    reg = STTProviderRegistry(keystore=ks)
    ctrl = APIsController(vault, registry=reg, fallback_keystore=ks, events_root=ev_root)

    ctrl.zone.set_api_key("groq", "gsk_FAKEVAULT00000000DEMO")
    ctrl.zone.set_api_key("deepgram", "dg_FAKEVAULT00000000DEMO")
    ctrl.set_provider_allowed("groq", True)
    ctrl.set_provider_allowed("deepgram", True)
    reg.availability.put("groq:whisper-large-v3-turbo", AvailabilityResult("groq", "whisper-large-v3-turbo", AvailabilityStatus.AVAILABLE, latency_ms=44))
    reg.availability.put("deepgram:nova-3", AvailabilityResult("deepgram", "nova-3", AvailabilityStatus.AVAILABLE, latency_ms=89))
    reg.availability.put("openai:whisper-1", AvailabilityResult("openai", "whisper-1", AvailabilityStatus.CONSENT_REQUIRED))
    reg.availability.put("nvidia:nvidia/parakeet-tdt-0.6b-v2", AvailabilityResult("nvidia", "nvidia/parakeet-tdt-0.6b-v2", AvailabilityStatus.TIMEOUT))

    try:
        for mode in ("light", "dark"):
            tm.set_mode(mode, app=app)
            tm.set_text_scale(1.0, app=app)
            tm.apply(app)

            # 1. Locked state
            vault.lock()
            v_locked = APIsView(ctrl, theme_mode=mode)
            v_locked.resize(1100, 680)
            v_locked.show()
            app.processEvents()
            v_locked.grab().save(os.path.join(out_dir, f"locked_{mode}.png"))
            v_locked.close()

            # Unlock again (re-create with saved vault)
            # Re-init not needed: write test screenshot helper using fresh unlocked view
            break
    finally:
        vault.close()

    # Capture remaining states cleanly while unlocked
    vault2 = VoiceVault(keys_dir=os.path.join(_TMP, "vault2"), time_cost=1, memory_cost=1024, parallelism=2)
    vault2.initialize(generate_memorable_passphrase(6))
    ctrl2 = APIsController(vault2, registry=reg, fallback_keystore=ks, events_root=ev_root)
    ctrl2.zone.set_api_key("groq", "gsk_FAKEVAULT00000000DEMO")
    ctrl2.zone.set_api_key("deepgram", "dg_FAKEVAULT00000000DEMO")
    ctrl2.set_provider_allowed("groq", True)
    ctrl2.set_provider_allowed("deepgram", True)
    ctrl2.zone.set_pin("482910")
    try:
        for mode in ("light", "dark"):
            tm.set_mode(mode, app=app)
            tm.set_text_scale(1.0, app=app)
            tm.apply(app)

            if mode == "dark":
                # Also grab locked_dark with full themed background
                v_lk = APIsView(APIsController(VoiceVault(keys_dir=os.path.join(_TMP, "lk_empty"), time_cost=1, memory_cost=1024, parallelism=2), registry=reg, fallback_keystore=ks), theme_mode=mode)
                tm.apply(app, v_lk)
                v_lk.resize(1100, 680)
                v_lk.show()
                app.processEvents()
                v_lk.grab().save(os.path.join(out_dir, "locked_dark.png"))
                v_lk.close()

            # 2. Unlocked providers
            view = APIsView(ctrl2, theme_mode=mode)
            rows = ctrl2.worker_scan_events(lambda *_: None, None, ev_root)
            view._populate_events_table(rows)
            view.last_checked_label.setText(f"Last checked: {reg.availability.last_checked}")
            view.resize(1160, 860)
            view.show()
            app.processEvents()
            view.grab().save(os.path.join(out_dir, f"unlocked_providers_{mode}.png"))

            # 3. Preview visible
            view._on_preview_result("groq", (True, "gs••••••••••DEMO", "ok", 0))
            app.processEvents()
            view.grab().save(os.path.join(out_dir, f"preview_visible_{mode}.png"))
            view.hide_preview()

            # 4. Event assignment table cropped
            view.events_table.parentWidget().grab().save(os.path.join(out_dir, f"events_table_{mode}.png"))
            view.close()

            # 5. PIN setup
            d_setup = PinSetupDialog(ctrl2)
            d_setup.show()
            app.processEvents()
            d_setup.grab().save(os.path.join(out_dir, f"pin_setup_{mode}.png"))
            d_setup.close()

            # 6. PIN entry
            d_ent = PinEntryDialog("Groq", lockout_sec=0)
            d_ent.show()
            app.processEvents()
            d_ent.grab().save(os.path.join(out_dir, f"pin_entry_{mode}.png"))
            d_ent.close()

            # 7. Wrong PIN / locked-out
            d_lock = PinEntryDialog("Groq", lockout_sec=900)
            d_lock.show()
            app.processEvents()
            d_lock.grab().save(os.path.join(out_dir, f"pin_locked_out_{mode}.png"))
            d_lock.close()

            # 8. Remove confirmation dialog
            mb = QMessageBox(
                QMessageBox.Icon.Question,
                "Remove API Key",
                "Remove the saved Groq API key from the encrypted vault?\n\nIf you lose a key, you must create a new one at Groq.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            mb.show()
            app.processEvents()
            mb.grab().save(os.path.join(out_dir, f"remove_confirm_{mode}.png"))
            mb.close()
    finally:
        vault2.close()
    print(f"Saved Phase AP screenshots to {out_dir}")


if __name__ == "__main__":
    main()
