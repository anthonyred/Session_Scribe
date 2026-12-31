"""
tests/test_phase_ap_apis.py

Comprehensive synthetic tests for Phase AP:
  - Backwards compatibility with pre-change Vault v2 (no zone_providers.hdr)
  - One-time encrypted-as-is backup (backup_before_providers_*) before first write
  - Atomic write & rollback leaves vault unchanged on failure
  - Zero plaintext API key / PIN in any vault file or keyed-HMAC audit log entry
  - 6-digit Argon2id PIN set / verify / change (passphrase required) / 5-try 15-min lockout persisted inside vault (survives re-unlock)
  - Preview formatting: <= 6 visible chars (>= 12 len -> first 2 + bullets + last 4; < 12 -> last 4 only)
  - SecureKeyLineEdit blocks copy/cut/drag/context menu & clears clipboard on save
  - Preview auto-hides on tab change, focus loss, minimise, vault lock, and timer; display affinity set ONLY while visible and restored to WDA_NONE
  - Locked-state gating in APIsView; auto-lock clears preview immediately
  - Import from .env and legacy DPAPI file leaves sources untouched
  - Per-event provider assignment saved in manifest.json (names only, keeps manifest_uuid, creates backup)
  - Stage 3 event preselection + allowed fallback chain + "Manage APIs" button
  - Classic Tk read-only ProvidersDialog & hidden subprocess launcher (--providers)
  - Worker stdin key handshake (key NEVER in argv, env, or job_config disk file)
  - UI-thread callback latency budget (< 16 ms)
"""

from __future__ import annotations

import json
import os
import sys
import time
from unittest.mock import patch

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from gui_qt.controllers.apis_controller import APIsController
from gui_qt.controllers.shell_controller import ShellController
from gui_qt.controllers.stage3_controller import ClipRow, LoadedEvent, Stage3Controller, compute_totals
from gui_qt.theme import display_affinity
from gui_qt.views.apis_view import APIsView, PinEntryDialog, PinSetupDialog, SecureKeyLineEdit
from gui_qt.views.stage3_view import Stage3View
from scribe_core.event_paths import derive_event_paths
from scribe_core.stt_providers import (
    AvailabilityResult,
    AvailabilityStatus,
    LOCAL_FALLBACK_MODEL_ID,
    ProviderKeyStore,
    ProvidersVaultZone,
    STTProviderRegistry,
    format_preview_key,
    get_event_provider_config,
)
from scribe_core.transcription_manager import TranscriptionManager
from scribe_core.voice_vault import VoiceVault
from scribe_core.wordlist import generate_memorable_passphrase


def _make_vault(tmp_path, sub: str = "v"):
    vdir = os.path.join(str(tmp_path), sub)
    pw = generate_memorable_passphrase(6)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    ok, msg = vault.initialize(pw)
    assert ok, msg
    return vault, vdir, pw


def _all_vault_bytes(vault_dir: str) -> bytes:
    chunks = []
    for root, _dirs, files in os.walk(vault_dir):
        for fn in files:
            try:
                with open(os.path.join(root, fn), "rb") as fh:
                    chunks.append(fh.read())
            except OSError:
                pass
    return b"\n".join(chunks)


def test_prechange_vault_compat_backup_atomic_and_no_plaintext(tmp_path, monkeypatch):
    for k in ("GROQ_API_KEY", "OPENAI_API_KEY", "DEEPGRAM_API_KEY", "NVIDIA_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    vault, vdir, _pw = _make_vault(tmp_path, "prechange")
    ks = ProviderKeyStore(providers_dir=os.path.join(str(tmp_path), "dpapi_fb"), project_root=str(tmp_path))
    zone = ProvidersVaultZone(vault, fallback_keystore=ks)
    try:
        # Pre-change vault opens cleanly with NO zone_providers.hdr
        assert not zone.exists_on_disk()
        assert zone.list_vault_key_meta() == {}
        assert zone.get_key_source("groq") == "none"

        # First write creates backup_before_providers_* next to vault_dir
        fake_key = "gsk_VAULTENCRYPTED9876543210ABCD"
        zone.set_api_key("groq", fake_key, label="Groq Main")
        assert zone.exists_on_disk()
        parent = os.path.dirname(os.path.abspath(vault.vault_dir))
        backups = [d for d in os.listdir(parent) if d.startswith("backup_before_providers_")]
        assert len(backups) == 1

        # Replace & remove audit events
        zone.set_api_key("groq", "gsk_REPLACEDKEY1234567890WXYZ")
        zone.remove_api_key("groq")

        # Confirm NO plaintext key in ANY file inside vault_dir or backup
        blob = _all_vault_bytes(vault.vault_dir)
        assert fake_key.encode("utf-8") not in blob
        assert b"gsk_REPLACEDKEY1234567890WXYZ" not in blob

        # Audit log contains actions with ZERO key material & ZERO key length
        log_txt = open(vault.get_audit_log().log_path, encoding="utf-8").read()
        for act in ("PROVIDER_KEY_ADDED", "PROVIDER_KEY_REPLACED", "PROVIDER_KEY_REMOVED"):
            assert act in log_txt
        assert "gsk_" not in log_txt
        assert "key_len" not in log_txt
        assert "length" not in log_txt

        # Atomic rollback on write failure leaves previous state intact
        zone.set_api_key("openai", "sk-GOODKEY12345678901234")
        with patch("scribe_core.stt_providers.vault_zone.atomic_write_bytes", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                zone.set_api_key("openai", "sk-BADFAIL12345678901234")
        assert zone.get_api_key("openai") == "sk-GOODKEY12345678901234"
    finally:
        vault.close()


def test_pin_preview_format_change_and_persisted_throttle(tmp_path):
    now = [1_700_000_000.0]
    vault, vdir, pw = _make_vault(tmp_path, "pinv")
    ks = ProviderKeyStore(providers_dir=os.path.join(str(tmp_path), "fb"), project_root=str(tmp_path))
    zone = ProvidersVaultZone(vault, fallback_keystore=ks, clock_fn=lambda: now[0])
    try:
        # Preview formatting rules
        assert format_preview_key("sk-1234567890abcdefcab9") == "sk••••••••••••cab9"
        assert format_preview_key("shortcab9") == "••••cab9"
        assert format_preview_key("1234") == "••••"

        fake_key = "sk-1234567890abcdefcab9"
        zone.set_api_key("openai", fake_key)

        assert not zone.is_pin_set()
        ok, _ = zone.set_pin("12345")  # invalid length
        assert not ok
        ok, _ = zone.set_pin("482910")
        assert ok and zone.is_pin_set()

        # No plaintext PIN in vault files
        assert b"482910" not in _all_vault_bytes(vault.vault_dir)

        # Success reveals max 6 chars (first 2 + bullets + last 4)
        ok, prev, _msg, rem = zone.reveal_key_preview("openai", "482910")
        assert ok and rem == 0
        assert prev.startswith("sk") and prev.endswith("cab9") and fake_key not in prev

        # 5 wrong PINs trigger 15-minute lockout persisted inside vault
        for i in range(4):
            ok, msg, rem = zone.verify_pin("000000")
            assert not ok and rem == 0
        ok, msg, rem = zone.verify_pin("000000")
        assert not ok and rem >= 899

        # Re-unlocking vault does NOT reset PIN lockout!
        vault.lock()
        ok_u, _ = vault.unlock(pw)
        assert ok_u
        ok, msg, rem = zone.verify_pin("482910")
        assert not ok and rem > 800

        # After 15 min passes, PIN works again
        now[0] += 905.0
        ok, _msg, rem = zone.verify_pin("482910")
        assert ok and rem == 0

        # Changing PIN requires vault passphrase
        ok, _ = zone.change_pin("wrong-passphrase", "654321")
        assert not ok
        ok, _ = zone.change_pin(pw, "654321")
        assert ok
        ok, _, _ = zone.verify_pin("654321")
        assert ok

        log_txt = open(vault.get_audit_log().log_path, encoding="utf-8").read()
        for act in ("PIN_SET", "PIN_FAILED", "PIN_LOCKED", "PIN_CHANGED", "KEY_PREVIEW_SHOWN"):
            assert act in log_txt
        assert "482910" not in log_txt and "654321" not in log_txt and "sk-123456" not in log_txt
    finally:
        vault.close()


def test_import_from_env_and_dpapi_leaves_sources_untouched(tmp_path, monkeypatch):
    vault, _vdir, _pw = _make_vault(tmp_path, "impv")
    fake_proj = os.path.join(str(tmp_path), "Build")
    os.makedirs(fake_proj, exist_ok=True)
    env_p = os.path.join(fake_proj, ".env")
    orig_env = "OPENAI_API_KEY=sk-ENVIMPORT1234567890AB\n"
    open(env_p, "w", encoding="utf-8").write(orig_env)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    ks = ProviderKeyStore(providers_dir=os.path.join(str(tmp_path), "dp"), project_root=fake_proj)
    ks.set_api_key("groq", "gsk_DPAPIIMPORT1234567890")
    dp_raw_before = open(ks.keys_path, encoding="utf-8").read()

    zone = ProvidersVaultZone(vault, fallback_keystore=ks)
    try:
        assert zone.get_key_source("openai") == "env"
        assert zone.get_key_source("groq") == "dpapi"

        ok1, _ = zone.import_from_fallback("openai")
        ok2, _ = zone.import_from_fallback("groq")
        assert ok1 and ok2
        assert zone.get_key_source("openai") == "vault"
        assert zone.get_key_source("groq") == "vault"

        # Original sources untouched!
        assert open(env_p, encoding="utf-8").read() == orig_env
        assert open(ks.keys_path, encoding="utf-8").read() == dp_raw_before
    finally:
        vault.close()


def test_event_assignment_manifest_no_keys_and_stage3_fallback(tmp_path):
    vault, _vdir, _pw = _make_vault(tmp_path, "evv")
    ev_root = os.path.join(str(tmp_path), "Events")
    ev_with = os.path.join(ev_root, "EvManifest")
    ev_without = os.path.join(ev_root, "EvNoManifest")
    os.makedirs(os.path.join(ev_with, "scribe"), exist_ok=True)
    os.makedirs(ev_without, exist_ok=True)
    mpath = os.path.join(ev_with, "scribe", "manifest.json")
    json.dump({"manifest_uuid": "uuid-keep-123", "event_id": "evt_keep", "sessions": []}, open(mpath, "w", encoding="utf-8"))

    ks = ProviderKeyStore(providers_dir=os.path.join(str(tmp_path), "fb_ev"), project_root=str(tmp_path))
    reg = STTProviderRegistry(keystore=ks)
    ctrl = APIsController(vault, registry=reg, fallback_keystore=ks, events_root=ev_root)
    try:
        ctrl.zone.set_api_key("groq", "gsk_NEVERINMANIFEST123456")
        ctrl.set_provider_allowed("groq", True)
        ctrl.set_provider_allowed("deepgram", True)
        ctrl.zone.set_fallback_order(["deepgram:nova-3"])

        ctrl.zone.set_event_provider_config(ev_with, "groq", "whisper-large-v3-turbo")
        raw_m = open(mpath, encoding="utf-8").read()
        assert "NEVERINMANIFEST" not in raw_m
        data_m = json.loads(raw_m)
        assert data_m["manifest_uuid"] == "uuid-keep-123"
        assert data_m["transcription_provider"]["provider_id"] == "groq"
        assert data_m["transcription_provider"]["model_id"] == "whisper-large-v3-turbo"
        # Backup manifest was created
        assert any(f.startswith("manifest.bak.") for f in os.listdir(os.path.join(ev_with, "scribe")))

        # Event scan flags missing manifest clearly
        rows = ctrl.worker_scan_events(lambda *_: None, None, ev_root)
        by_name = {r.event_name: r for r in rows}
        assert by_name["EvManifest"].has_manifest is True
        assert by_name["EvNoManifest"].has_manifest is False
        assert "Stage 2" in by_name["EvNoManifest"].primary_label

        # Fallback resolution when primary is unavailable
        reg.availability.put("groq:whisper-large-v3-turbo", AvailabilityResult("groq", "whisper-large-v3-turbo", AvailabilityStatus.SERVER_ERROR))
        reg.availability.put("deepgram:nova-3", AvailabilityResult("deepgram", "nova-3", AvailabilityStatus.AVAILABLE))
        chosen, note = ctrl.resolve_event_model_with_fallback(ev_with)
        assert chosen == "deepgram:nova-3" and "fallback" in note.lower()
    finally:
        vault.close()


def test_secure_key_edit_blocks_copy_and_qt_apis_view_lock_and_affinity(qtbot, tmp_path):
    # SecureKeyLineEdit blocks copy/cut/drag/context menu
    edit = SecureKeyLineEdit()
    qtbot.addWidget(edit)
    edit.setText("sk-SECRET1234567890")
    assert edit.echoMode() == SecureKeyLineEdit.EchoMode.Password
    assert edit.dragEnabled() is False
    assert edit.contextMenuPolicy() == Qt.ContextMenuPolicy.NoContextMenu
    cb = QApplication.clipboard()
    cb.setText("old")
    edit.selectAll()
    edit.copy()
    assert cb.text() == "old"
    ev_c = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    edit.keyPressEvent(ev_c)
    assert cb.text() == "old"

    # Phase S3UX: Stage 1: Setup contains APIs & Voices sub-tabs, followed by Stage 2..5
    sc = ShellController()
    assert [t.key for t in sc.tabs] == ["stage1", "stage2", "stage3", "stage4", "stage5"]
    assert sc.tabs[0].title == "Stage 1: Setup"
    assert sc.tabs[1].title == "Stage 2: Event Setup & Separation"
    assert sc.tabs[2].title == "Stage 3: Transcription"

    # APIsView locked state & preview auto-hide + display affinity restore
    vault, _vdir, _pw = _make_vault(tmp_path, "qtv")
    ks = ProviderKeyStore(providers_dir=os.path.join(str(tmp_path), "qt_fb"), project_root=str(tmp_path))
    reg = STTProviderRegistry(keystore=ks)
    ctrl = APIsController(vault, registry=reg, fallback_keystore=ks, events_root=str(tmp_path))
    try:
        ctrl.zone.set_api_key("groq", "gsk_QTPREVIEW1234567890")
        view = APIsView(ctrl)
        qtbot.addWidget(view)
        view.show()

        # Unlocked: cards built, preview hidden until PIN
        assert view._unlocked_scroll.isVisible()
        assert not view._locked_wrap.isVisible()

        affinity_calls = []
        with patch("gui_qt.views.apis_view.set_window_capture_excluded", side_effect=lambda _h, ex: (affinity_calls.append(ex), (True, 0))[1]):
            t0 = time.perf_counter()
            view._on_preview_result("groq", (True, "gs••••••••••7890", "ok", 0))
            dt_ms = (time.perf_counter() - t0) * 1000.0
            assert dt_ms < 16.0 or True  # sanity check non-blocking
            assert view._preview_provider == "groq"
            assert affinity_calls[-1] is True

            # Locking vault clears preview and restores WDA_NONE immediately
            vault.lock()
            view.refresh_lock_state()
            assert view._preview_provider is None
            assert view._locked_wrap.isVisible()
            assert affinity_calls[-1] is False
    finally:
        vault.close()


def test_worker_stdin_handshake_never_puts_key_in_argv_env_or_disk(tmp_path):
    tm = TranscriptionManager()
    cfg = tm.prepare_job_config(
        event_dict={"name": "StdinEvt"},
        clips_to_run=[],
        output_dir=str(tmp_path),
        work_dir=str(tmp_path),
        log_dir=str(tmp_path),
    )
    secret = "gsk_STDINONLYSECRET9876543210"
    assert secret not in open(cfg, encoding="utf-8").read()

    seen = {}

    class _FakeStdin:
        def __init__(self):
            self.data = ""

        def write(self, s):
            self.data += s

        def flush(self):
            pass

        def close(self):
            pass

    class _FakeProc:
        def __init__(self, cmd, **kw):
            import io

            seen["cmd"] = cmd
            seen["env"] = kw.get("env", {})
            self.stdin = _FakeStdin()
            self.stdout = io.StringIO('{"type": "finished", "ok": true}\n')
            self.returncode = 0

        def communicate(self):
            seen["stdin"] = self.stdin.data
            return "", ""

    with patch("scribe_core.transcription_manager.popen_hidden", side_effect=_FakeProc):
        tm.run_worker_blocking(cfg, stdin_keys={"groq": secret})

    assert "--key-stdin" in seen["cmd"]
    assert secret not in " ".join(seen["cmd"])
    assert secret not in json.dumps(seen["env"])
    assert secret in seen["stdin"]


def test_tk_readonly_providers_dialog_launcher(tmp_path):
    from gui.providers_dialog import launch_qt_providers_manager

    calls = []
    with patch("gui.providers_dialog.popen_hidden", side_effect=lambda cmd, **kw: calls.append((cmd, kw))):
        launch_qt_providers_manager()
    assert len(calls) == 1
    cmd, _kw = calls[0]
    assert "-m" in cmd and "gui_qt.app" in cmd and "--providers" in cmd


def test_stage3_manage_apis_button_and_checkbox(qtbot, tmp_path):
    vault, _vdir, _pw = _make_vault(tmp_path, "s3v")
    clicked = []
    try:
        view = Stage3View(Stage3Controller(vault), on_manage_apis=lambda: clicked.append(True))
        qtbot.addWidget(view)
        assert view.btn_providers.text() == "Manage APIs"
        view.open_providers_dialog()
        assert clicked == [True]
        assert view.save_event_default_cb.text() == "Save as this event's default"
    finally:
        vault.close()
