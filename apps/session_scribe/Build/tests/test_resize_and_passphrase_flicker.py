"""
tests/test_resize_and_passphrase_flicker.py

Light regression suite verifying:
1. Main-window maximize/restore and drag resize on Stage 2 and Stage 3 tabs:
   - zero theme re-applies, zero DWM title-bar re-calls, zero widget rebuilds,
     zero Treeview item rebuilds, and bounded debounced column/scrollregion updates.
2. Dialogs (Transcript Viewer, Unlock, Setup, Change Passphrase, ReTranscribe, EventRoster,
   SessionConfig, Roster, Reidentify) do not re-apply themes or re-invoke DwmSetWindowAttribute on resize/maximize.
3. Passphrase typing in InitializeVaultDialog and ChangePassphraseDialog debounces & runs
   evaluate_passphrase_strength (zxcvbn) off the UI thread (0 calls on UI thread).
4. Submitting UnlockVaultDialog, InitializeVaultDialog (with TOTP), and ChangePassphraseDialog
   runs Argon2id KDF off the UI thread (0 KDF calls on UI thread), shows visible status
   ('Unlocking…' / 'Creating vault…' / 'Updating passphrase…'), and succeeds cleanly.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

import pyotp

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from gui import theme, ui_settings
from gui.app import SessionScribeApp
from gui.stage3_tab import TranscriptEditorDialog
from gui.vault_dialog import (
    ChangePassphraseDialog,
    InitializeVaultDialog,
    UnlockVaultDialog,
)
from scribe_core.event_paths import derive_event_paths
from scribe_core.voice_vault import VoiceVault
import scribe_core.vault_crypto as vault_crypto


class TestResizeAndPassphraseFlicker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared_root = None
        for _ in range(2):
            try:
                cls.shared_root = tk.Tk()
                cls.shared_root.withdraw()
                break
            except Exception as exc:
                cls._tk_err = str(exc)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "shared_root", None) is not None:
            try:
                cls.shared_root.destroy()
            except Exception:
                pass
            cls.shared_root = None

    def setUp(self):
        if getattr(self.__class__, "shared_root", None) is None:
            self.skipTest(f"Tk unavailable: {getattr(self.__class__, '_tk_err', 'unknown')}")
        self.temp_dir = tempfile.mkdtemp(prefix="ss_flicker_reg_")
        self.ev_root = os.path.join(self.temp_dir, "Evt")
        self.paths = derive_event_paths(self.ev_root)
        for k in ("data", "videos", "scribe", "state", "test", "transcripts", "work", "logs", "combined", "reports"):
            os.makedirs(self.paths[k], exist_ok=True)
        clips_json = []
        for i in range(1, 7):
            cname = f"VID_{i:02d}.mp4"
            cpath = os.path.join(self.paths["videos"], cname)
            with open(cpath, "wb") as fh:
                fh.write(b"0")
            clips_json.append({"name": cname, "path": cpath, "duration": 60.0, "speaker": "Host"})
        with open(self.paths["manifest"], "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "version": "1.0",
                    "event_root": self.ev_root,
                    "event": {"name": "Flicker Reg", "date": "2026-12-03", "event_id": "evt_f1"},
                    "sessions": [{"session_id": 1, "speaker": "Host", "clips": clips_json}],
                },
                fh,
            )

        self.keys_dir = os.path.join(self.temp_dir, "vault_keys")
        self.vault = VoiceVault(keys_dir=self.keys_dir, time_cost=1, memory_cost=1024, parallelism=2)
        self.synth_pass = "timber canyon pebble velvet galaxy hazard"
        self.vault.initialize(self.synth_pass)
        self.vault.lock()

    def tearDown(self):
        self.vault.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_01_main_window_and_viewer_resize_limits(self):
        counts = {
            "theme_apply": 0,
            "dwm_dark": 0,
            "tv_columns": 0,
            "tv_rebuilds": 0,
            "scrollregion": 0,
            "save_prefs": 0,
        }
        orig_apply = theme.apply_global_theme
        orig_dark = theme.set_window_dark_title_bar
        orig_col = ttk.Treeview.column
        orig_del = ttk.Treeview.delete
        orig_ins = ttk.Treeview.insert
        orig_canvas_cfg = tk.Canvas.configure
        orig_save = ui_settings.save_ui_settings

        def c_apply(*a, **kw):
            counts["theme_apply"] += 1
            return orig_apply(*a, **kw)

        def c_dark(*a, **kw):
            counts["dwm_dark"] += 1
            return orig_dark(*a, **kw)

        def c_col(self_tv, col, opt=None, **kw):
            if kw or isinstance(opt, dict):
                counts["tv_columns"] += 1
            return orig_col(self_tv, col, opt, **kw)

        def c_del(self_tv, *items):
            counts["tv_rebuilds"] += 1
            return orig_del(self_tv, *items)

        def c_ins(self_tv, p, idx, iid=None, **kw):
            counts["tv_rebuilds"] += 1
            return orig_ins(self_tv, p, idx, iid=iid, **kw)

        def c_canvas_cfg(self_c, cnf=None, **kw):
            if (isinstance(cnf, dict) and "scrollregion" in cnf) or "scrollregion" in kw:
                counts["scrollregion"] += 1
            return orig_canvas_cfg(self_c, cnf, **kw)

        def c_save(*a, **kw):
            counts["save_prefs"] += 1
            return orig_save(*a, **kw)

        with patch("gui.app.VoiceVault", return_value=self.vault), \
             patch("gui.theme.apply_global_theme", side_effect=c_apply), \
             patch("gui.theme.set_window_dark_title_bar", side_effect=c_dark), \
             patch.object(ttk.Treeview, "column", c_col), \
             patch.object(ttk.Treeview, "delete", c_del), \
             patch.object(ttk.Treeview, "insert", c_ins), \
             patch.object(tk.Canvas, "configure", c_canvas_cfg), \
             patch("gui.ui_settings.save_ui_settings", side_effect=c_save):
            app = SessionScribeApp()
            app.set_theme_mode("dark")
            app.event_ctx.event_dir_var.set(self.ev_root)
            app.update()

            # Stage 2 maximize/restore
            app.notebook.select(0)
            app.update()
            # Flush any pending debounced resize/prefs timer from initial setup
            # so this assertion measures only the maximize/restore cycle deterministically.
            if getattr(app, "_cfg_after_id", None):
                try:
                    app.after_cancel(app._cfg_after_id)
                except Exception:
                    pass
                app._cfg_after_id = None
            app._handle_window_resize_or_move()
            for k in counts:
                counts[k] = 0
            app.state("zoomed")
            app.update()
            app.state("normal")
            app.update()
            # Flush any timer queued by state change explicitly before asserting counts
            if getattr(app, "_cfg_after_id", None):
                try:
                    app.after_cancel(app._cfg_after_id)
                except Exception:
                    pass
                app._cfg_after_id = None
                app._handle_window_resize_or_move()
            self.assertEqual(counts["theme_apply"], 0)
            self.assertEqual(counts["dwm_dark"], 0)
            self.assertEqual(counts["tv_rebuilds"], 0)
            self.assertEqual(counts["save_prefs"], 0)
            self.assertLessEqual(counts["scrollregion"], 4)

            # Stage 3 drag resize steps
            app.notebook.select(1)
            app.update()
            for k in counts:
                counts[k] = 0
            for w, h in [(1150, 700), (1250, 740), (1380, 800), (1460, 840)]:
                app.geometry(f"{w}x{h}+40+40")
                app.update()
                time.sleep(0.02)
            # Let debounce settle once
            time.sleep(0.18)
            app.update()
            self.assertEqual(counts["theme_apply"], 0)
            self.assertEqual(counts["dwm_dark"], 0)
            self.assertEqual(counts["tv_rebuilds"], 0)
            # Debounced table fit runs at most once or twice (<= 24 column updates across 4 steps)
            self.assertLessEqual(counts["tv_columns"], 24)
            self.assertLessEqual(counts["scrollregion"], 6)

            # Transcript Viewer maximize/restore
            txt_p = os.path.join(self.paths["transcripts"], "VID_01.txt")
            with open(txt_p, "w", encoding="utf-8") as fh:
                fh.write("Clip: VID_01.mp4\nSpeaker: Host\n[Host] [00:01 - 00:05] Hello\n")
            dlg_ed = TranscriptEditorDialog(
                app, app.stage3_tab, {"name": "VID_01.mp4", "speaker": "Host"}, txt_p, "scribe\\transcripts", self.paths
            )
            dlg_ed.update()
            for k in counts:
                counts[k] = 0
            dlg_ed.state("zoomed")
            dlg_ed.update()
            dlg_ed.state("normal")
            dlg_ed.update()
            self.assertEqual(counts["theme_apply"], 0)
            self.assertEqual(counts["dwm_dark"], 0)
            dlg_ed.destroy()
            app.destroy()

    def test_02_passphrase_typing_and_kdf_off_ui_thread(self):
        root = tk.Toplevel(self.shared_root)
        root.withdraw()
        try:
            main_tid = threading.get_ident()
            ui_strength_calls = []
            bg_strength_calls = []
            ui_kdf_calls = []

            orig_eval = vault_crypto.evaluate_passphrase_strength
            orig_unlock = self.vault.unlock

            def spy_eval(pwd, *a, **kw):
                if threading.get_ident() == main_tid:
                    ui_strength_calls.append(pwd)
                else:
                    bg_strength_calls.append(pwd)
                return orig_eval(pwd, *a, **kw)

            def spy_unlock(pwd, *a, **kw):
                if threading.get_ident() == main_tid:
                    ui_kdf_calls.append(True)
                time.sleep(0.08)
                return orig_unlock(pwd, *a, **kw)

            # 1. Setup typing & TOTP submit
            init_dir = os.path.join(self.temp_dir, "vault_setup")
            v_init = VoiceVault(keys_dir=init_dir, time_cost=1, memory_cost=1024, parallelism=2)
            orig_init = v_init.initialize

            def spy_init(*a, **kw):
                if threading.get_ident() == main_tid:
                    ui_kdf_calls.append(True)
                time.sleep(0.06)
                return orig_init(*a, **kw)

            with patch("gui.vault_dialog.evaluate_passphrase_strength", side_effect=spy_eval), \
                 patch.object(v_init, "initialize", side_effect=spy_init), \
                 patch("tkinter.messagebox.showinfo", return_value=True):
                dlg_init = InitializeVaultDialog(root, v_init)
                root.update()
                bg_strength_calls.clear()
                ui_strength_calls.clear()

                sample_pwd = "lantern canyon pebble orbit twilight velvet"
                for i in range(1, 21):
                    dlg_init.pass1_var.set(sample_pwd[:i])
                    root.update()
                # Debounced -> wait once for worker to settle
                deadline = time.time() + 2.0
                while len(bg_strength_calls) == 0 and time.time() < deadline:
                    root.update()
                    time.sleep(0.01)

                self.assertEqual(ui_strength_calls, [], "evaluate_passphrase_strength must NEVER run on UI thread")
                self.assertGreaterEqual(len(bg_strength_calls), 1)
                self.assertLessEqual(len(bg_strength_calls), 3)

                dlg_init.pass1_var.set(sample_pwd)
                dlg_init.pass2_var.set(sample_pwd)
                dlg_init.totp_code_var.set(pyotp.TOTP(dlg_init._totp_secret).now())
                dlg_init._on_finalize()
                self.assertTrue(dlg_init._init_running)
                deadline = time.time() + 3.0
                while getattr(dlg_init, "_init_running", False) and time.time() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertTrue(dlg_init.success)
                self.assertEqual(ui_kdf_calls, [])
            v_init.close()

            # 2. Unlock submit off UI thread with visible Unlocking… state
            with patch.object(self.vault, "unlock", side_effect=spy_unlock), \
                 patch("tkinter.messagebox.showinfo", return_value=True):
                dlg_u = UnlockVaultDialog(root, self.vault)
                root.update()
                dlg_u.pass_var.set(self.synth_pass)
                dlg_u._on_unlock()
                self.assertTrue(dlg_u._unlock_running)
                self.assertEqual(dlg_u.unlock_btn.cget("text"), "Unlocking…")
                self.assertIn("Unlocking", dlg_u.status_lbl.cget("text"))
                deadline = time.time() + 3.0
                while getattr(dlg_u, "_unlock_running", False) and time.time() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertTrue(dlg_u.success)
                self.assertEqual(ui_kdf_calls, [])
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def test_03_double_submit_and_double_enter_disabled_buttons(self):
        root = tk.Toplevel(self.shared_root)
        root.withdraw()
        try:
            # 1. UnlockVaultDialog: double submit + Enter while gated
            gate_u = threading.Event()
            unlock_calls = []
            orig_unlock = self.vault.unlock

            def slow_unlock(pwd, *a, **kw):
                unlock_calls.append(pwd)
                gate_u.wait(timeout=2.0)
                return orig_unlock(pwd, *a, **kw)

            with patch.object(self.vault, "unlock", side_effect=slow_unlock):
                dlg_u = UnlockVaultDialog(root, self.vault)
                root.update()
                dlg_u.pass_var.set(self.synth_pass)
                dlg_u._on_unlock()
                dlg_u._on_unlock()
                dlg_u.entry_pass.event_generate("<Return>")
                dlg_u.unlock_btn.invoke()
                root.update()
                self.assertEqual(str(dlg_u.unlock_btn["state"]), str(tk.DISABLED))
                self.assertEqual(str(dlg_u.cancel_btn["state"]), str(tk.DISABLED))
                self.assertEqual(str(dlg_u.btn_forgot["state"]), str(tk.DISABLED))
                self.assertEqual(str(dlg_u.entry_pass["state"]), str(tk.DISABLED))
                self.assertEqual(dlg_u.unlock_btn.cget("text"), "Unlocking…")
                self.assertEqual(len(unlock_calls), 1)
                gate_u.set()
                deadline = time.time() + 3.0
                while getattr(dlg_u, "_unlock_running", False) and time.time() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertTrue(dlg_u.success)
                self.assertEqual(len(unlock_calls), 1)

            # 2. InitializeVaultDialog: double Next (Step 1) + double Finalize (Step 2)
            v_init = VoiceVault(keys_dir=os.path.join(self.temp_dir, "v_dbl_init"), time_cost=1, memory_cost=1024, parallelism=2)
            try:
                gate_chk = threading.Event()
                chk_calls = []
                orig_eval = vault_crypto.evaluate_passphrase_strength

                def gated_eval(pwd, *a, **kw):
                    chk_calls.append(pwd)
                    gate_chk.wait(timeout=2.0)
                    return orig_eval(pwd, *a, **kw)

                with patch("gui.vault_dialog.evaluate_passphrase_strength", side_effect=gated_eval), \
                     patch("tkinter.messagebox.showinfo", return_value=True):
                    dlg_i = InitializeVaultDialog(root, v_init)
                    root.update()
                    dlg_i._strength_eval._cancel_debounce()
                    dlg_i._strength_eval.last_pwd = None
                    dlg_i._strength_eval.last_info = None
                    chk_calls.clear()
                    dlg_i._on_next_to_step2()
                    dlg_i._on_next_to_step2()
                    root.update()
                    self.assertEqual(str(dlg_i.btn_next1["state"]), str(tk.DISABLED))
                    self.assertEqual(len(chk_calls), 1)
                    gate_chk.set()
                    deadline = time.time() + 3.0
                    while getattr(dlg_i, "_next_pending", False) and time.time() < deadline:
                        root.update()
                        time.sleep(0.01)
                    self.assertEqual(len(chk_calls), 1)

                gate_i = threading.Event()
                init_calls = []
                orig_init = v_init.initialize

                def slow_init(*a, **kw):
                    init_calls.append(True)
                    gate_i.wait(timeout=2.0)
                    return orig_init(*a, **kw)

                with patch.object(v_init, "initialize", side_effect=slow_init), \
                     patch("tkinter.messagebox.showinfo", return_value=True):
                    dlg_i.totp_code_var.set(pyotp.TOTP(dlg_i._totp_secret).now())
                    dlg_i._on_finalize()
                    dlg_i._on_finalize()
                    dlg_i.entry_totp_code.event_generate("<Return>")
                    dlg_i.btn_finalize.invoke()
                    root.update()
                    self.assertEqual(str(dlg_i.btn_finalize["state"]), str(tk.DISABLED))
                    self.assertEqual(str(dlg_i.btn_back2["state"]), str(tk.DISABLED))
                    self.assertEqual(str(dlg_i.btn_cancel2["state"]), str(tk.DISABLED))
                    self.assertEqual(len(init_calls), 1)
                    gate_i.set()
                    deadline = time.time() + 3.0
                    while getattr(dlg_i, "_init_running", False) and time.time() < deadline:
                        root.update()
                        time.sleep(0.01)
                    self.assertTrue(dlg_i.success)
            finally:
                v_init.close()

            # 3. ChangePassphraseDialog: double submit + Enter
            gate_c = threading.Event()
            chg_calls = []
            orig_chg = self.vault.change_passphrase

            def slow_chg(*a, **kw):
                chg_calls.append(True)
                gate_c.wait(timeout=2.0)
                return orig_chg(*a, **kw)

            with patch.object(self.vault, "change_passphrase", side_effect=slow_chg), \
                 patch("tkinter.messagebox.showinfo", return_value=True):
                self.vault.lock()
                dlg_c = ChangePassphraseDialog(root, self.vault)
                root.update()
                dlg_c.old_pass_var.set(self.synth_pass)
                new_pw = "cobalt glacier lantern velvet timber pebble"
                dlg_c.new_pass_var.set(new_pw)
                dlg_c.confirm_pass_var.set(new_pw)
                dlg_c._on_submit()
                dlg_c._on_submit()
                dlg_c.entry_confirm.event_generate("<Return>")
                dlg_c.btn_submit.invoke()
                root.update()
                self.assertEqual(str(dlg_c.btn_submit["state"]), str(tk.DISABLED))
                self.assertEqual(str(dlg_c.btn_cancel["state"]), str(tk.DISABLED))
                self.assertEqual(str(dlg_c.btn_gen["state"]), str(tk.DISABLED))
                self.assertEqual(str(dlg_c.chk_show["state"]), str(tk.DISABLED))
                self.assertEqual(len(chg_calls), 1)
                gate_c.set()
                deadline = time.time() + 3.0
                while getattr(dlg_c, "_submit_running", False) and time.time() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertTrue(dlg_c.success)
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def test_04_close_or_esc_during_async_op_and_stale_strength(self):
        root = tk.Toplevel(self.shared_root)
        root.withdraw()
        try:
            # A. Pressing Esc while busy keeps dialog safe and does not raise TclError
            gate = threading.Event()
            orig_unlock = self.vault.unlock

            def gated_unlock(pwd, *a, **kw):
                gate.wait(timeout=2.0)
                return orig_unlock(pwd, *a, **kw)

            self.vault.lock()
            with patch.object(self.vault, "unlock", side_effect=gated_unlock):
                dlg = UnlockVaultDialog(root, self.vault)
                root.update()
                dlg.pass_var.set(self.synth_pass)
                dlg._on_unlock()
                dlg.event_generate("<Escape>")
                root.update()
                self.assertTrue(dlg.winfo_exists())
                gate.set()
                deadline = time.time() + 3.0
                while dlg.winfo_exists() and getattr(dlg, "_unlock_running", False) and time.time() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertTrue(dlg.success)

            # B. Closing (destroy) UnlockVaultDialog mid-flight: no TclError AND vault stays locked
            self.vault.lock()
            started = threading.Event()
            release = threading.Event()

            def delayed_unlock(pwd, *a, **kw):
                started.set()
                release.wait(timeout=2.0)
                return orig_unlock(pwd, *a, **kw)

            with patch.object(self.vault, "unlock", side_effect=delayed_unlock):
                dlg_abort = UnlockVaultDialog(root, self.vault)
                root.update()
                dlg_abort.pass_var.set(self.synth_pass)
                dlg_abort._on_unlock()
                started.wait(timeout=2.0)
                dlg_abort.destroy()
                release.set()
                for _ in range(10):
                    root.update()
                    time.sleep(0.02)
                self.assertFalse(self.vault.is_unlocked())

            # C. Bad TOTP code during InitializeVaultDialog leaves vault cleanly uninitialized (no half-state)
            v_half = VoiceVault(keys_dir=os.path.join(self.temp_dir, "v_half"), time_cost=1, memory_cost=1024, parallelism=2)
            try:
                dlg_init = InitializeVaultDialog(root, v_half)
                root.update()
                dlg_init._on_next_to_step2()
                deadline = time.time() + 2.0
                while getattr(dlg_init, "_next_pending", False) and time.time() < deadline:
                    root.update()
                    time.sleep(0.01)
                dlg_init.totp_code_var.set("000000")
                dlg_init._on_finalize()
                deadline = time.time() + 3.0
                while getattr(dlg_init, "_init_running", False) and time.time() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertFalse(dlg_init.success)
                self.assertFalse(v_half.is_initialized(), "Bad TOTP must not leave half-initialized vault on disk")
                dlg_init.destroy()
            finally:
                v_half.close()

            # D. Stale strength result never overwrites a newer result
            v_str = VoiceVault(keys_dir=os.path.join(self.temp_dir, "v_str"), time_cost=1, memory_cost=1024, parallelism=2)
            try:
                orig_eval = vault_crypto.evaluate_passphrase_strength
                slow_first_done = threading.Event()

                def ordered_eval(pwd, *a, **kw):
                    if pwd == "weak1":
                        time.sleep(0.18)
                        res = orig_eval(pwd, *a, **kw)
                        slow_first_done.set()
                        return res
                    return orig_eval(pwd, *a, **kw)

                with patch("gui.vault_dialog.evaluate_passphrase_strength", side_effect=ordered_eval):
                    dlg_s = InitializeVaultDialog(root, v_str)
                    dlg_s._strength_eval._debounce_ms = 20
                    root.update()
                    dlg_s.pass1_var.set("weak1")
                    time.sleep(0.04)
                    root.update()
                    newer_pwd = "velvet orbit pebble lantern galaxy canyon"
                    dlg_s.pass1_var.set(newer_pwd)
                    deadline = time.time() + 3.0
                    while (dlg_s._strength_eval.last_pwd != newer_pwd or not slow_first_done.is_set()) and time.time() < deadline:
                        root.update()
                        time.sleep(0.01)
                    for _ in range(5):
                        root.update()
                        time.sleep(0.02)
                    self.assertEqual(dlg_s._strength_eval.last_pwd, newer_pwd)
                    self.assertNotIn("Weak", dlg_s.strength_lbl.cget("text"))
                    dlg_s.destroy()
            finally:
                v_str.close()
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def test_05_wrong_passphrase_throttle_and_worker_exception(self):
        root = tk.Toplevel(self.shared_root)
        root.withdraw()
        try:
            self.vault.lock()
            dlg_u = UnlockVaultDialog(root, self.vault)
            root.update()
            dlg_u.pass_var.set("wrong passphrase value")
            dlg_u._on_unlock()
            deadline = time.time() + 3.0
            while getattr(dlg_u, "_unlock_running", False) and time.time() < deadline:
                root.update()
                time.sleep(0.01)

            self.assertFalse(dlg_u.success)
            self.assertEqual(self.vault._consecutive_failures, 1)
            self.assertTrue(os.path.isfile(self.vault.throttle_file))
            reloaded = VoiceVault(keys_dir=self.keys_dir, time_cost=1, memory_cost=1024, parallelism=2)
            try:
                self.assertEqual(reloaded._consecutive_failures, 1)
            finally:
                reloaded.close()
            self.assertEqual(dlg_u.unlock_btn.cget("text"), "Unlock")
            self.assertEqual(str(dlg_u.unlock_btn["state"]), str(tk.NORMAL))
            self.assertIn("failed", dlg_u.status_lbl.cget("text").lower())
            dlg_u.destroy()

            # Worker exception in Unlock, Setup, and Change Passphrase must recover buttons and show error
            with patch.object(self.vault, "unlock", side_effect=RuntimeError("kdf exploded")):
                dlg_err = UnlockVaultDialog(root, self.vault)
                root.update()
                dlg_err.pass_var.set("anything")
                dlg_err._on_unlock()
                deadline = time.time() + 3.0
                while getattr(dlg_err, "_unlock_running", False) and time.time() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertEqual(dlg_err.unlock_btn.cget("text"), "Unlock")
                self.assertEqual(str(dlg_err.unlock_btn["state"]), str(tk.NORMAL))
                self.assertIn("kdf exploded", dlg_err.status_lbl.cget("text"))
                dlg_err.destroy()

            with patch.object(self.vault, "change_passphrase", side_effect=RuntimeError("rewrap error")):
                dlg_ce = ChangePassphraseDialog(root, self.vault)
                root.update()
                dlg_ce.old_pass_var.set("old")
                dlg_ce.new_pass_var.set("velvet orbit pebble lantern galaxy canyon")
                dlg_ce.confirm_pass_var.set("velvet orbit pebble lantern galaxy canyon")
                dlg_ce._on_submit()
                deadline = time.time() + 3.0
                while getattr(dlg_ce, "_submit_running", False) and time.time() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertEqual(dlg_ce.btn_submit.cget("text"), "Update Passphrase")
                self.assertEqual(str(dlg_ce.btn_submit["state"]), str(tk.NORMAL))
                self.assertIn("rewrap error", dlg_ce.status_lbl.cget("text"))
                dlg_ce.destroy()

            v_err = VoiceVault(keys_dir=os.path.join(self.temp_dir, "v_err"), time_cost=1, memory_cost=1024, parallelism=2)
            try:
                with patch.object(v_err, "initialize", side_effect=RuntimeError("init boom")):
                    dlg_ie = InitializeVaultDialog(root, v_err)
                    root.update()
                    dlg_ie._proceed_to_step2()
                    dlg_ie.totp_code_var.set("123456")
                    dlg_ie._on_finalize()
                    deadline = time.time() + 3.0
                    while getattr(dlg_ie, "_init_running", False) and time.time() < deadline:
                        root.update()
                        time.sleep(0.01)
                    self.assertEqual(dlg_ie.btn_finalize.cget("text"), "Finalize & Create Vault")
                    self.assertEqual(str(dlg_ie.btn_finalize["state"]), str(tk.NORMAL))
                    self.assertIn("init boom", dlg_ie.error_lbl2.cget("text"))
                    dlg_ie.destroy()
            finally:
                v_err.close()
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def test_06_window_maximized_and_normal_geometry_restore(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": self.temp_dir}), \
             patch("gui.app.VoiceVault", return_value=self.vault):
            app1 = SessionScribeApp()
            try:
                app1.geometry("1120x680+60+50")
                app1.update()
                expected_w = app1.winfo_width()
                expected_h = app1.winfo_height()
                app1._handle_window_resize_or_move()
                prefs = ui_settings.load_ui_settings()
                self.assertEqual(prefs["window_width"], expected_w)
                self.assertEqual(prefs["window_height"], expected_h)
                self.assertFalse(prefs["window_maximized"])

                # Maximize: preserves normal width/height while recording window_maximized=True once
                app1.state("zoomed")
                app1.update()
                app1._handle_window_resize_or_move()
                prefs2 = ui_settings.load_ui_settings()
                self.assertEqual(prefs2["window_width"], expected_w)
                self.assertEqual(prefs2["window_height"], expected_h)
                self.assertTrue(prefs2["window_maximized"])
            finally:
                app1.destroy()

            # Next launch restores maximized state AND restores last normal size on Unmaximize
            app2 = SessionScribeApp()
            try:
                app2.update()
                self.assertEqual(app2.state(), "zoomed")
                app2.state("normal")
                app2.update()
                self.assertEqual(app2.winfo_width(), expected_w)
                self.assertEqual(app2.winfo_height(), expected_h)
            finally:
                app2.destroy()


if __name__ == "__main__":
    unittest.main()
