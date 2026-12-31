"""
scripts/capture_task_a_and_voice_map_screenshots.py

Captures light & dark offscreen screenshots (synthetic data & fake keys ONLY,
isolated temp dir — NEVER touches real vault, D:\\Events, or Build\\.env!):
  - Task A Save/Cancel states -> Docs/ui_migration/qap_screenshots/
  - Task B Voice Features Map -> Docs/ui_migration/voice_map_screenshots/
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

_TMP = tempfile.mkdtemp(prefix="ss_ta_vm_shots_")
os.environ["SESSION_SCRIBE_DATA_DIR"] = _TMP
os.environ["LOCALAPPDATA"] = _TMP

from PySide6.QtWidgets import QApplication, QMessageBox

from gui_qt.controllers.apis_controller import APIsController
from gui_qt.controllers.enrollment_controller import EnrollmentController
from gui_qt.controllers.roster_controller import RosterController
from gui_qt.controllers.vault_controller import VaultController
from gui_qt.theme.manager import ThemeManager
from gui_qt.views.apis_view import APIsView, PinSetupDialog
from gui_qt.views.enrollment_dialog import VoiceProfileEnrollmentDialog
from gui_qt.views.main_window import MainWindow
from gui_qt.views.roster_dialogs import EventRosterDialog, GlobalRosterDialog, SessionConfigDialog
from gui_qt.views.vault_dialogs import ChangePassphraseDialog, QuarantineManagerDialog, TOTPSetupDialog
from scribe_core.session_grouper import SessionInfo
from scribe_core.stt_providers import AvailabilityResult, AvailabilityStatus, ProviderKeyStore, STTProviderRegistry
from scribe_core.voice_vault import VoiceVault
from scribe_core.wordlist import generate_memorable_passphrase


def main() -> None:
    qap_dir = os.path.join(_DOCS, "ui_migration", "qap_screenshots")
    vm_dir = os.path.join(_DOCS, "ui_migration", "voice_map_screenshots")
    os.makedirs(qap_dir, exist_ok=True)
    os.makedirs(vm_dir, exist_ok=True)

    app = QApplication.instance() or QApplication([])
    tm = ThemeManager(settings_path=os.path.join(_TMP, "ui.ini"))

    vdir = os.path.join(_TMP, "vault")
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize(generate_memorable_passphrase(6))

    ks = ProviderKeyStore(providers_dir=os.path.join(_TMP, "dpapi_fb"), project_root=_TMP)
    reg = STTProviderRegistry(keystore=ks)
    ctrl = APIsController(vault, registry=reg, fallback_keystore=ks, events_root=os.path.join(_TMP, "Events"))
    ctrl.zone.set_api_key("groq", "gsk_FAKEVAULT00000000DEMO")
    ctrl.set_provider_allowed("groq", True)
    reg.availability.put("groq:whisper-large-v3-turbo", AvailabilityResult("groq", "whisper-large-v3-turbo", AvailabilityStatus.AVAILABLE, latency_ms=42))

    vctrl = VaultController(vault)
    ectrl = EnrollmentController(vault)
    rctrl = RosterController(vault)

    try:
        for mode in ("light", "dark"):
            tm.set_mode(mode, app=app)
            tm.set_text_scale(1.0, app=app)
            tm.apply(app)

            # ---- Task A: Save/Cancel screenshots ----
            view = APIsView(ctrl, theme_mode=mode, auto_test_after_save=False)
            view.resize(1120, 760)
            view.show()
            app.processEvents()
            view.grab().save(os.path.join(qap_dir, f"save_cancel_idle_{mode}.png"))

            # Editing with unsaved changes
            st = view._card_map["groq"]
            view._begin_key_edit("groq")
            st["key_edit"].setText("gsk_FAKENEWKEY0000000DEMO")
            st["consent"].setChecked(False)
            app.processEvents()
            view.grab().save(os.path.join(qap_dir, f"save_cancel_editing_{mode}.png"))

            # Saving state
            st["saving"] = True
            st["btn_save"].setText("Saving...")
            st["btn_save"].setEnabled(False)
            st["btn_cancel"].setEnabled(False)
            st["edit_badge"].setText("Saving...")
            st["edit_badge"].set_kind("neutral")
            st["edit_badge"].show()
            app.processEvents()
            view.grab().save(os.path.join(qap_dir, f"save_cancel_saving_{mode}.png"))

            # Saved state
            st["saving"] = False
            st["btn_save"].setText("Save")
            st["key_row_wrap"].hide()
            st["key_editor_open"] = False
            st["dirty"] = False
            st["edit_badge"].setText("Saved 16:45")
            st["edit_badge"].set_kind("success")
            st["edit_badge"].show()
            app.processEvents()
            view.grab().save(os.path.join(qap_dir, f"save_cancel_saved_{mode}.png"))

            # Discard prompt
            box = QMessageBox(QMessageBox.Icon.Warning, "Unsaved changes", "You have unsaved API or provider changes.\nSave your changes, discard them, or stay on this screen?")
            box.addButton("Save", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("Stay", QMessageBox.ButtonRole.RejectRole)
            box.show()
            app.processEvents()
            box.grab().save(os.path.join(qap_dir, f"save_cancel_discard_prompt_{mode}.png"))
            box.close()

            # Lock-discard notice (hosted inside MainWindow so dark theme fills properly)
            mw_lk = MainWindow(theme_manager=tm, vault=vault, open_providers=True)
            mw_lk.resize(1120, 680)
            mw_lk.show()
            app.processEvents()
            mw_lk._apis_page._begin_key_edit("groq")
            mw_lk._apis_page._card_map["groq"]["key_edit"].setText("gsk_DISCARDED0000000DEMO")
            mw_lk._apis_page._lock_notice_text = "Vault locked - unsaved changes discarded"
            mw_lk._apis_page.locked_notice_banner.set_message("Vault locked - unsaved changes discarded", "warn")
            mw_lk._apis_page.locked_notice_banner.show()
            mw_lk._apis_page._locked_wrap.show()
            mw_lk._apis_page._unlocked_scroll.hide()
            app.processEvents()
            mw_lk.grab().save(os.path.join(qap_dir, f"save_cancel_lock_discard_{mode}.png"))
            mw_lk._apis_page.discard_all_unsaved()
            mw_lk.close()
            view.close()

            # ---- Task B: Voice Map screenshots ----
            mw = MainWindow(theme_manager=tm, vault=vault, demo=False)
            mw.resize(1180, 740)
            mw.show()
            app.processEvents()
            mw.grab().save(os.path.join(vm_dir, f"stage2_enroll_entry_{mode}.png"))
            mw.close()

            dlg_enr = VoiceProfileEnrollmentDialog(ectrl)
            dlg_enr.show()
            app.processEvents()
            dlg_enr.grab().save(os.path.join(vm_dir, f"enrollment_dialog_{mode}.png"))
            dlg_enr.close()

            dlg_er = EventRosterDialog(rctrl, "evt_demo")
            dlg_er.show()
            app.processEvents()
            dlg_er.grab().save(os.path.join(vm_dir, f"event_roster_dialog_{mode}.png"))
            dlg_er.close()

            dlg_gr = GlobalRosterDialog(rctrl, [{"name": "Alice Sample", "role": "Speaker"}, {"name": "Bob Sample", "role": "Host"}])
            dlg_gr.show()
            app.processEvents()
            dlg_gr.grab().save(os.path.join(vm_dir, f"global_roster_dialog_{mode}.png"))
            dlg_gr.close()

            dlg_sc = SessionConfigDialog(rctrl, SessionInfo(session_id=1, speaker_name="S01", clips=[]), [{"alias": "S01", "name": "Alice Sample"}, {"alias": "S02", "name": "Bob Sample"}])
            dlg_sc.show()
            app.processEvents()
            dlg_sc.grab().save(os.path.join(vm_dir, f"session_config_dialog_{mode}.png"))
            dlg_sc.close()

            dlg_q = QuarantineManagerDialog(vctrl)
            dlg_q.show()
            app.processEvents()
            dlg_q.grab().save(os.path.join(vm_dir, f"quarantine_dialog_{mode}.png"))
            dlg_q.close()

            dlg_totp = TOTPSetupDialog(vctrl)
            dlg_totp.show()
            app.processEvents()
            dlg_totp.grab().save(os.path.join(vm_dir, f"totp_setup_dialog_{mode}.png"))
            dlg_totp.close()

            dlg_cp = ChangePassphraseDialog(vctrl)
            dlg_cp.show()
            app.processEvents()
            dlg_cp.grab().save(os.path.join(vm_dir, f"change_passphrase_dialog_{mode}.png"))
            dlg_cp.close()

            dlg_pin = PinSetupDialog(ctrl)
            dlg_pin.show()
            app.processEvents()
            dlg_pin.grab().save(os.path.join(vm_dir, f"pin_setup_dialog_{mode}.png"))
            dlg_pin.close()
    finally:
        vault.close()
    print(f"Saved Task A shots to {qap_dir} and Voice Map shots to {vm_dir}")


if __name__ == "__main__":
    main()
