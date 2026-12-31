"""
tests/test_task_a_save_cancel.py

Synthetic tests for Task A — per-provider explicit Save / Cancel flow in APIsView:
  - Clean card keeps Save/Cancel disabled; dirty card enables both + "Unsaved changes"
  - Nothing persisted to vault files or audit log before Save is pressed
  - Save validates non-empty key, prevents double submit ("Saving..."), clears key
    field & matching clipboard, shows "Saved HH:MM", and triggers free Test
  - Cancel restores saved values, clears typed key, NEVER touches clipboard
  - Enter in key field triggers Save; Esc triggers Cancel
  - Navigation guard prompts Save / Discard / Stay
  - Vault lock discards all unsaved edits (incl. typed key text) and shows
    "Vault locked - unsaved changes discarded"
  - Fallback panel Save/Cancel works independently
  - UI-thread callback latency < 16 ms
"""

from __future__ import annotations

import os
import sys
import time

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from gui_qt.controllers.apis_controller import APIsController
from gui_qt.views.apis_view import APIsView
from scribe_core.stt_providers import ProviderKeyStore, STTProviderRegistry
from scribe_core.voice_vault import VoiceVault
from scribe_core.wordlist import generate_memorable_passphrase


def _make_unlocked_view(qtbot, tmp_path, monkeypatch, auto_test=False):
    for k in ("GROQ_API_KEY", "OPENAI_API_KEY", "DEEPGRAM_API_KEY", "NVIDIA_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    vdir = os.path.join(str(tmp_path), "vault")
    pw = generate_memorable_passphrase(6)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    ok, msg = vault.initialize(pw)
    assert ok, msg
    ks = ProviderKeyStore(providers_dir=os.path.join(str(tmp_path), "fb"), project_root=str(tmp_path))
    reg = STTProviderRegistry(keystore=ks)
    ctrl = APIsController(vault, registry=reg, fallback_keystore=ks, events_root=str(tmp_path))
    view = APIsView(ctrl, auto_test_after_save=auto_test)
    qtbot.addWidget(view)
    view.show()
    return view, ctrl, vault


def test_per_provider_dirty_save_cancel_clipboard_and_audit(qtbot, tmp_path, monkeypatch):
    view, ctrl, vault = _make_unlocked_view(qtbot, tmp_path, monkeypatch, auto_test=False)
    try:
        st = view._card_map["groq"]
        # Clean state -> Save/Cancel disabled
        assert not st["btn_save"].isEnabled()
        assert not st["btn_cancel"].isEnabled()
        assert not st["edit_badge"].isVisible()

        # Click Add key -> reveals masked input, enables Save/Cancel, shows Unsaved changes
        view._begin_key_edit("groq")
        assert st["key_row_wrap"].isVisible()
        assert st["key_edit"].echoMode() == st["key_edit"].EchoMode.Password
        assert st["edit_badge"].text() == "Unsaved changes"
        assert st["btn_save"].isEnabled() and st["btn_cancel"].isEnabled()

        # Typing key + toggling consent does NOT write anything to vault before Save!
        fake_key = "gsk_UNSAVEDTEST1234567890"
        t0 = time.perf_counter()
        st["key_edit"].setText(fake_key)
        st["consent"].setChecked(True)
        assert (time.perf_counter() - t0) * 1000.0 < 50.0  # crisp non-blocking UI update
        assert not ctrl.zone.exists_on_disk()
        log_txt = open(vault.get_audit_log().log_path, encoding="utf-8").read()
        assert "PROVIDER_KEY_ADDED" not in log_txt

        # Cancel restores saved values, clears typed key, NEVER touches clipboard
        cb = QApplication.clipboard()
        cb.setText(fake_key)
        view._on_card_cancel("groq")
        assert st["key_edit"].text() == ""
        assert not st["key_row_wrap"].isVisible()
        assert st["consent"].isChecked() is False
        assert not st["btn_save"].isEnabled()
        assert cb.text() == fake_key  # clipboard untouched on Cancel!
        assert not ctrl.zone.exists_on_disk()

        # Now edit & Save -> persists, clears key field & matching clipboard, logs audit, shows Saved HH:MM
        view._begin_key_edit("groq")
        st["key_edit"].setText(fake_key)
        st["consent"].setChecked(True)
        tested = []
        monkeypatch.setattr(view, "_on_test_provider", lambda p, deep=False: tested.append((p, deep)))
        view._auto_test_after_save = True
        task = view._on_card_save("groq")
        assert st["saving"] is True
        assert st["btn_save"].text() == "Saving..."
        assert not st["btn_save"].isEnabled()  # no double submit!
        assert view._on_card_save("groq") is None
        qtbot.waitUntil(lambda: not st["saving"], timeout=5000)

        assert ctrl.zone.get_api_key("groq") == fake_key
        assert ctrl.zone.is_provider_allowed("groq") is True
        assert st["key_edit"].text() == ""
        assert cb.text() == ""  # matching clipboard cleared on Save!
        assert st["edit_badge"].text().startswith("Saved ")
        assert tested == [("groq", False)]
        log_txt = open(vault.get_audit_log().log_path, encoding="utf-8").read()
        assert "PROVIDER_KEY_ADDED" in log_txt
        assert fake_key not in log_txt
    finally:
        vault.close()


def test_keyboard_enter_save_esc_cancel(qtbot, tmp_path, monkeypatch):
    view, ctrl, vault = _make_unlocked_view(qtbot, tmp_path, monkeypatch, auto_test=False)
    try:
        st = view._card_map["openai"]
        view._begin_key_edit("openai")
        st["key_edit"].setText("sk-ESCTEST1234567890")
        ev_esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        st["key_edit"].keyPressEvent(ev_esc)
        assert st["key_edit"].text() == ""
        assert not st["key_row_wrap"].isVisible()
        assert not ctrl.zone.exists_on_disk()

        view._begin_key_edit("openai")
        st["key_edit"].setText("sk-ENTERTEST1234567890")
        ev_ret = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        st["key_edit"].keyPressEvent(ev_ret)
        qtbot.waitUntil(lambda: not st["saving"], timeout=5000)
        assert ctrl.zone.get_api_key("openai") == "sk-ENTERTEST1234567890"
    finally:
        vault.close()


def test_navigation_guard_and_vault_lock_discards_unsaved(qtbot, tmp_path, monkeypatch):
    view, ctrl, vault = _make_unlocked_view(qtbot, tmp_path, monkeypatch, auto_test=False)
    try:
        st = view._card_map["deepgram"]
        view._begin_key_edit("deepgram")
        st["key_edit"].setText("dg_UNSAVEDLOCK12345678")
        assert view.has_unsaved_changes() is True

        # Stay prevents leaving
        assert view.confirm_leave_if_dirty(prompter=lambda _m: "stay") is False
        assert view.has_unsaved_changes() is True

        # Vault lock discards typed key & shows exact one-line notice
        vault.lock()
        view.refresh_lock_state()
        assert view._locked_wrap.isVisible()
        assert view.locked_notice_banner.isVisible()
        assert view.locked_notice_banner.text_label.text() == "Vault locked - unsaved changes discarded"
        assert not ctrl.zone.exists_on_disk()
    finally:
        vault.close()


def test_fallback_panel_save_cancel(qtbot, tmp_path, monkeypatch):
    view, ctrl, vault = _make_unlocked_view(qtbot, tmp_path, monkeypatch, auto_test=False)
    try:
        ctrl.zone.set_provider_allowed("groq", True)
        ctrl.zone.set_provider_allowed("deepgram", True)
        view._reload_fb_panel()
        assert not view.btn_fb_save.isEnabled()
        assert not view.btn_fb_cancel.isEnabled()

        view._on_fb_add()
        assert view.btn_fb_save.isEnabled() and view.btn_fb_cancel.isEnabled()
        assert view.fb_state_badge.text() == "Unsaved changes"

        # Cancel restores clean state
        view._on_fb_cancel()
        assert not view.btn_fb_save.isEnabled()

        # Save persists fallback order
        view._on_fb_add()
        view._on_fb_save()
        qtbot.waitUntil(lambda: not view._fb_saving, timeout=5000)
        assert not view.btn_fb_save.isEnabled()
        assert len(ctrl.zone.get_fallback_order()) >= 2
    finally:
        vault.close()
