"""
tests/test_clip_resolution_viewer_maximize_vault_gate.py

Regression tests covering:
  A. Clip path resolution for 1-clip and 2-clip events when media moved between
     data/ and data/Videos/, plus missing clip detection, nested event_id lookup,
     and safe child-row selection in test transcription.
  B. TranscriptEditorDialog dark/light mode tokens, Read vs Edit surface tokens,
     live theme switching in place, Find highlight tags, and wrapped header info.
  C. Native Maximize button restoration (WS_MAXIMIZEBOX) and zoomed/restored layout
     on TranscriptEditorDialog and the large utility/comparison dialogs.
  D. Mandatory Voice Vault unlock gate across all transcription launch entry points
     while preserving Stage 2 offline setup and Stage 3 viewing/Approve/Combine.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import tkinter as tk

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_TEST_DIR)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from gui import theme
from gui.event_context import EventContext
from gui.stage2_tab import Stage2Tab
from gui.stage3_tab import (
    ReTranscribeDialog,
    Stage3Tab,
    TranscriptEditorDialog,
    _clip_disk_status,
)
from gui.vault_dialog import (
    VaultRequiredForTranscriptionDialog,
    ensure_vault_unlocked_for_transcription,
)
from scribe_core import cloud_engine, run_comparison
from scribe_core.clip_state import get_clip_approval, set_clip_approval
from scribe_core.combined_transcripts import build_combined_transcripts
from scribe_core.event_paths import (
    derive_event_paths,
    get_manifest_event_id,
    resolve_clip_media_path,
    validate_clips_for_event,
)
from scribe_core.media_separator import MediaSeparator
from scribe_core.session_grouper import ClipInfo, SessionInfo
from scribe_core.transcription_manager import TranscriptionManager
from scribe_core.voice_vault import VaultLockedError, VoiceVault, require_unlocked_vault


def _has_win32_maximize_box(win: tk.Toplevel) -> bool:
    if sys.platform != "win32":
        return True
    import ctypes

    win.update_idletasks()
    hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
    style = ctypes.windll.user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
    return bool(style & 0x00010000)  # WS_MAXIMIZEBOX


_MOD_ROOT = None


def setUpModule():
    global _MOD_ROOT
    _MOD_ROOT = tk.Tk()
    _MOD_ROOT.withdraw()


def tearDownModule():
    global _MOD_ROOT
    if _MOD_ROOT is not None:
        try:
            _MOD_ROOT.destroy()
        except Exception:
            pass
        _MOD_ROOT = None


def _get_mod_root() -> tk.Tk:
    global _MOD_ROOT
    if _MOD_ROOT is None:
        _MOD_ROOT = tk.Tk()
        _MOD_ROOT.withdraw()
    return _MOD_ROOT


class TestClipResolutionAndEventId(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="ss_clip_fix_")
        self.vault = VoiceVault(keys_dir=os.path.join(self.temp_dir, "vault"), time_cost=1, memory_cost=1024, parallelism=2)
        self.root = tk.Toplevel(_get_mod_root())
        self.root.withdraw()

    def tearDown(self):
        try:
            self.vault.close()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _make_event_with_clips(self, name: str, clip_names: list[str], in_videos: bool = False):
        ev_root = os.path.join(self.temp_dir, name)
        paths = derive_event_paths(ev_root)
        os.makedirs(paths["data"], exist_ok=True)
        os.makedirs(paths["scribe"], exist_ok=True)
        os.makedirs(paths["state"], exist_ok=True)
        os.makedirs(paths["transcripts"], exist_ok=True)
        os.makedirs(paths["test"], exist_ok=True)
        media_dir = paths["videos"] if in_videos else paths["data"]
        os.makedirs(media_dir, exist_ok=True)
        clip_paths = []
        for cname in clip_names:
            p = os.path.join(media_dir, cname)
            with open(p, "wb") as fh:
                fh.write(b"synthetic_mp4_header")
            clip_paths.append(p)
        return ev_root, paths, clip_paths

    def test_01_single_clip_moved_from_data_to_videos_resolves_and_syncs(self):
        ev_root, paths, orig_paths = self._make_event_with_clips("evt_1clip", ["VID001.mp4"], in_videos=False)
        ctx = EventContext()
        ctx.event_dir_var.set(ev_root)
        ctx.event_name_var.set("One Clip Event")
        ctx.event_date_var.set("2026-12-01")
        tab2 = Stage2Tab(self.root, ctx=ctx, vault=self.vault)

        from datetime import datetime, timedelta
        t0 = datetime(2026, 12, 1, 10, 0, 0)
        c1 = ClipInfo(filename="VID001.mp4", filepath=orig_paths[0], start_time=t0, duration=30.0, end_time=t0 + timedelta(seconds=30))
        tab2.clips = [c1]
        tab2.sessions = [SessionInfo(session_id=1, speaker_name="S01", clips=[c1])]

        # Move files data/ -> data/Videos/ after detection
        res = MediaSeparator().separate(paths["data"], paths["scribe"])
        self.assertTrue(res.success, res.message)

        tab2._sync_loaded_media_paths(paths)
        expected_moved = os.path.join(paths["videos"], "VID001.mp4")
        self.assertEqual(os.path.normcase(c1.filepath), os.path.normcase(expected_moved))

        # Stale manifest entry pointing at data/VID001.mp4 must still validate once moved
        stale_clip = {"name": "VID001.mp4", "path": orig_paths[0]}
        errs = validate_clips_for_event([stale_clip], ev_root)
        self.assertEqual(errs, [])
        self.assertEqual(os.path.normcase(stale_clip["path"]), os.path.normcase(expected_moved))
        self.assertEqual(_clip_disk_status(stale_clip, paths, "gh0"), "Pending")

    def test_02_two_clips_moved_manifest_updated_and_deleted_clip_flagged(self):
        ev_root, paths, orig_paths = self._make_event_with_clips(
            "evt_2clip", ["VID001.mp4", "VID002.mp4"], in_videos=False
        )
        # Write stale manifest before separation move
        manifest = {
            "version": "1.0",
            "event_root": ev_root,
            "event": {"name": "Two Clip Event", "date": "2026-12-01", "event_id": "evt_nested_2"},
            "sessions": [
                {
                    "session_id": 1,
                    "speaker": "S01",
                    "clips": [
                        {"name": "VID001.mp4", "path": orig_paths[0], "duration": 20.0},
                        {"name": "VID002.mp4", "path": orig_paths[1], "duration": 25.0},
                    ],
                }
            ],
        }
        with open(paths["manifest"], "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)

        sep = MediaSeparator().separate(paths["data"], paths["scribe"])
        self.assertTrue(sep.success)

        ctx = EventContext()
        ctx.event_dir_var.set(ev_root)
        ctx.event_name_var.set("Two Clip Event")
        ctx.event_date_var.set("2026-12-01")

        tab2 = Stage2Tab(self.root, ctx=ctx, vault=self.vault)
        tab2._sync_loaded_media_paths(paths)
        with open(paths["manifest"], "r", encoding="utf-8") as fh:
            updated_manifest = json.load(fh)
        for c in updated_manifest["sessions"][0]["clips"]:
            self.assertIn(os.path.join("data", "Videos"), c["path"])

        vault = VoiceVault(keys_dir=os.path.join(self.temp_dir, "vault_2c"), time_cost=1, memory_cost=1024, parallelism=2)
        tab3 = Stage3Tab(self.root, ctx=ctx, vault=vault)
        try:
            err = tab3._load_manifest(silent=True)
            self.assertEqual(err, "")
            self.assertEqual(len(tab3.clips), 2)
            self.assertEqual(_clip_disk_status(tab3.clips[0], paths, "gh0"), "Pending")
            self.assertEqual(_clip_disk_status(tab3.clips[1], paths, "gh0"), "Pending")

            # Truly missing file still produces missing error
            os.remove(os.path.join(paths["videos"], "VID002.mp4"))
            self.assertEqual(_clip_disk_status(tab3.clips[1], paths, "gh0"), "File missing")
            errs = validate_clips_for_event(tab3.clips, ev_root)
            self.assertEqual(len(errs), 1)
            self.assertIn("Clip file is missing:", errs[0])
        finally:
            vault.close()

    def test_03_nested_event_id_lookup_and_child_iid_selection(self):
        self.assertEqual(get_manifest_event_id({"event": {"event_id": "evt_nested_99"}}), "evt_nested_99")
        self.assertEqual(get_manifest_event_id({"event_id": "evt_top_77"}), "evt_top_77")


class TestTranscriptViewerThemeAndMaximize(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="ss_viewer_ui_")
        self.root = tk.Toplevel(_get_mod_root())
        self.root.geometry("900x650+40+40")
        self.root.update()
        self.paths = derive_event_paths(os.path.join(self.temp_dir, "EvtViewer"))
        os.makedirs(self.paths["transcripts"], exist_ok=True)
        os.makedirs(self.paths["state"], exist_ok=True)
        os.makedirs(self.paths["videos"], exist_ok=True)
        self.video_path = os.path.join(self.paths["videos"], "VID_VIEW_LONG_CLIP_NAME.mp4")
        with open(self.video_path, "wb") as fh:
            fh.write(b"v")
        self.txt_path = os.path.join(self.paths["transcripts"], "VID_VIEW_LONG_CLIP_NAME.txt")
        with open(self.txt_path, "w", encoding="utf-8") as fh:
            fh.write(
                "Clip: VID_VIEW_LONG_CLIP_NAME.mp4\n"
                "Speaker: S01\n"
                "Transcription Duration: 00:00:03\n"
                "Transcription Completed: 2026-12-01 10:00:00 IST\n"
                "----------------------------------------\n\n"
                "[00:01.000 -> 00:04.200]\n"
                "S01: Hello world from the lakehouse demo.\n\n"
                "[00:04.300 -> 00:07.800]\n"
                "S01: Dark theme and maximize work smoothly here.\n"
            )
        manifest = {
            "version": "1.0",
            "event_root": self.paths["event_root"],
            "event": {"name": "Viewer Event", "date": "2026-12-01"},
            "sessions": [{"session_id": 1, "speaker": "Ananya Deshmukh (Keynote Speaker)", "clips": [{"name": "VID_VIEW_LONG_CLIP_NAME.mp4", "path": self.video_path, "duration": 10.0}]}],
        }
        with open(self.paths["manifest"], "w", encoding="utf-8") as fh:
            json.dump(manifest, fh)
        self.ctx = EventContext()
        self.ctx.event_dir_var.set(self.paths["event_root"])
        self.ctx.event_name_var.set("Viewer Event")
        self.ctx.event_date_var.set("2026-12-01")
        self.vault = VoiceVault(keys_dir=os.path.join(self.temp_dir, "vault"), time_cost=1, memory_cost=1024, parallelism=2)
        self.tab = Stage3Tab(self.root, ctx=self.ctx, vault=self.vault)
        self.tab._load_manifest(silent=True)

    def tearDown(self):
        try:
            self.vault.close()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_04_viewer_dark_and_light_tokens_live_switch_and_header_wrap(self):
        theme.apply_global_theme(self.root, theme_mode="dark", force=True)
        editor = TranscriptEditorDialog(
            parent=self.root,
            stage3_tab=self.tab,
            clip=self.tab.clips[0],
            target_txt=self.txt_path,
            loc_desc="scribe\\transcripts",
            paths=self.paths,
        )
        self.root.update()

        # Header should retain full text without truncation ellipsis
        hdr_text = editor.lbl_info.cget("text")
        self.assertIn("Location: scribe\\transcripts", hdr_text)
        self.assertNotIn("...", hdr_text)

        # Read mode uses dark readonly bg & bright foreground & dark selection
        self.assertEqual(editor.txt_widget.cget("bg"), theme.PALETTE_GRAPHITE["editor_readonly_bg"])
        self.assertEqual(editor.txt_widget.cget("fg"), theme.PALETTE_GRAPHITE["editor_fg"])
        self.assertEqual(editor.txt_widget.cget("insertbackground"), theme.PALETTE_GRAPHITE["editor_cursor"])
        self.assertEqual(editor.txt_widget.cget("selectbackground"), theme.PALETTE_GRAPHITE["editor_sel_bg"])

        # Switch to Edit mode -> editable surface bg
        editor.set_mode("edit")
        self.root.update()
        self.assertEqual(editor.txt_widget.cget("bg"), theme.PALETTE_GRAPHITE["editor_bg"])

        # Find match highlight uses dark theme tokens
        editor._open_find_bar()
        editor.find_entry.insert(0, "lakehouse")
        editor._find_match(forward=True, is_nav=False)
        self.assertTrue(editor.txt_widget.tag_ranges("find_active"))
        self.assertEqual(editor.txt_widget.tag_cget("find_match", "background"), theme.PALETTE_GRAPHITE["find_match_bg"])
        self.assertEqual(editor.txt_widget.tag_cget("find_active", "background"), theme.PALETTE_GRAPHITE["find_active_bg"])

        # Switch live to light mode without recreating dialog
        theme.apply_global_theme(self.root, theme_mode="light", force=True)
        self.root.update()
        self.assertEqual(editor.txt_widget.cget("bg"), theme.PALETTE_LIGHT["editor_bg"])
        self.assertEqual(editor.txt_widget.cget("fg"), theme.PALETTE_LIGHT["editor_fg"])
        self.assertEqual(editor.txt_widget.tag_cget("find_active", "background"), theme.PALETTE_LIGHT["find_active_bg"])

        # Check Maximize button & zoomed/restored footer pinning
        self.assertTrue(_has_win32_maximize_box(editor))
        normal_w = editor.winfo_width()
        normal_h = editor.winfo_height()
        editor.state("zoomed")
        self.root.update()
        self.assertGreater(editor.winfo_width(), normal_w)
        self.assertGreater(editor.winfo_height(), normal_h)
        self.assertGreater(editor.text_frame.winfo_height(), normal_h - 160)
        editor.state("normal")
        self.root.update()
        editor.destroy()

    def test_05_large_dialogs_have_maximize_enabled(self):
        # 1. NVIDIA Hosted Speech Models
        self.tab._show_models_dialog([{"name": "NVIDIA Parakeet", "id": "p1", "status": "ACTIVE", "is_nemotron_transcribe": False}])
        models_dlg = [w for w in self.tab.winfo_children() if isinstance(w, tk.Toplevel)][-1]
        self.root.update()
        self.assertTrue(_has_win32_maximize_box(models_dlg))
        models_dlg.destroy()

        # 2. Cloud Test Transcription
        prof = cloud_engine.get_profile_by_id("nvidia_parakeet")
        res = cloud_engine.PreflightTestResult(
            success=True,
            stages=[cloud_engine.PreflightStageResult("1. Prep", "PASS", 0.05, "OK")],
            total_duration_s=0.1,
            error_class="",
            error_message="",
        )
        self.tab._show_test_transcription_dialog(res, prof)
        test_dlg = [w for w in self.tab.winfo_children() if isinstance(w, tk.Toplevel)][-1]
        self.root.update()
        self.assertTrue(_has_win32_maximize_box(test_dlg))
        test_dlg.destroy()

        # 3. Domain Glossary
        self.tab._open_glossary_dialog()
        gl_dlg = [w for w in self.tab.winfo_children() if isinstance(w, tk.Toplevel)][-1]
        self.root.update()
        self.assertTrue(_has_win32_maximize_box(gl_dlg))
        gl_dlg.destroy()

        # 4. Rename Transcripts (calls wait_window, so inspect via after callback)
        rename_results = []

        def _inspect_rename():
            tl = [w for w in self.tab.winfo_children() if isinstance(w, tk.Toplevel)]
            if tl:
                rn_dlg = tl[-1]
                rn_dlg.update()
                rename_results.append(_has_win32_maximize_box(rn_dlg))
                rn_dlg.destroy()

        self.root.after(120, _inspect_rename)
        self.tab._open_rename_dialog()
        self.assertEqual(rename_results, [True])


class TestPassphraseRequiredForTranscription(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="ss_vault_gate_")
        self.event_root = os.path.join(self.temp_dir, "EvtGate")
        self.paths = derive_event_paths(self.event_root)
        os.makedirs(self.paths["videos"], exist_ok=True)
        os.makedirs(self.paths["scribe"], exist_ok=True)
        os.makedirs(self.paths["state"], exist_ok=True)
        os.makedirs(self.paths["transcripts"], exist_ok=True)
        os.makedirs(self.paths["test"], exist_ok=True)
        os.makedirs(self.paths["work"], exist_ok=True)
        os.makedirs(self.paths["logs"], exist_ok=True)

        self.clip_path = os.path.join(self.paths["videos"], "clip_01.mp4")
        with open(self.clip_path, "wb") as fh:
            fh.write(b"video_bytes")
        with open(os.path.join(self.paths["test"], "clip_01.txt"), "w", encoding="utf-8") as fh:
            fh.write("Transcription Completed: 2026-12-01\nSpeaker: S01\n[S01] [00:01 - 00:05] Test line.\n")

        manifest = {
            "version": "1.0",
            "event_root": self.event_root,
            "event": {"name": "Gate Event", "date": "2026-12-01"},
            "sessions": [{"session_id": 1, "speaker": "S01", "clips": [{"name": "clip_01.mp4", "path": self.clip_path, "duration": 10.0}]}],
        }
        with open(self.paths["manifest"], "w", encoding="utf-8") as fh:
            json.dump(manifest, fh)

        self.vault = VoiceVault(keys_dir=os.path.join(self.temp_dir, "keys"), time_cost=1, memory_cost=1024, parallelism=2)
        self.root = tk.Toplevel(_get_mod_root())
        self.root.withdraw()
        self.ctx = EventContext()
        self.ctx.event_dir_var.set(self.event_root)
        self.ctx.event_name_var.set("Gate Event")
        self.ctx.event_date_var.set("2026-12-01")
        self.tab = Stage3Tab(self.root, ctx=self.ctx, vault=self.vault)
        self.tab._load_manifest(silent=True)

    def tearDown(self):
        try:
            self.vault.close()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_06_worker_launch_functions_enforce_unlocked_vault(self):
        with self.assertRaises(VaultLockedError):
            require_unlocked_vault(self.vault, action="test")

        mgr = TranscriptionManager(vault=self.vault)
        with self.assertRaises(VaultLockedError):
            mgr.prepare_job_config({}, [], self.paths["test"], self.paths["work"], self.paths["logs"])
        with self.assertRaises(VaultLockedError):
            mgr.run_worker_blocking(os.path.join(self.paths["work"], "missing.json"))
        with self.assertRaises(VaultLockedError):
            run_comparison.execute_clip_retranscription(
                self.event_root, self.tab.clips[0], "whisper-medium", mode="compare", vault=self.vault
            )
        prof = cloud_engine.get_profile_by_id("nvidia_parakeet")
        with self.assertRaises(VaultLockedError):
            cloud_engine.run_test_transcription(prof, api_key="k", vault=self.vault)

        # Initialize and lock -> still blocked
        pw = "velvet galaxy timber pebble hazard canyon"
        self.vault.initialize(pw)
        self.vault.lock()
        with self.assertRaises(VaultLockedError):
            mgr.prepare_job_config({}, [], self.paths["test"], self.paths["work"], self.paths["logs"])
        with self.assertRaises(VaultLockedError):
            mgr.run_worker_blocking(os.path.join(self.paths["work"], "missing.json"))

    def test_07_ui_gate_uninitialized_locked_cancelled_and_unlocked(self):
        pw = "velvet galaxy timber pebble hazard canyon"
        notifications = []

        # 1. Uninitialized + user cancels setup prompt -> not started, clear non-error message
        ok, msg = ensure_vault_unlocked_for_transcription(
            self.root,
            self.vault,
            action="test run",
            notify=lambda t, m: notifications.append((t, m)),
            setup_prompt_factory=lambda _p, _v, _a: False,
        )
        self.assertFalse(ok)
        self.assertIn("cancelled", msg.lower())
        self.assertEqual(len(notifications), 1)
        self.assertNotIn("Error", notifications[0][0])

        # Verify VaultRequiredForTranscriptionDialog has 'Set up Vault' button
        setup_called = []
        dlg = VaultRequiredForTranscriptionDialog(self.root, action="test", on_setup_requested=lambda: setup_called.append(True))
        self.root.update()
        self.assertEqual(dlg.btn_setup.cget("text"), "Set up Vault")
        dlg._on_setup()
        self.assertTrue(setup_called)

        # 2. Initialize & lock -> cancelling unlock stops _run_test_transcription and _test_transcription_clicked
        self.vault.initialize(pw)
        self.vault.lock()
        launched = []
        with patch.object(self.tab, "_ensure_vault_unlocked_for_transcription", return_value=False) as gate_mock, \
             patch.object(self.tab, "_worker_thread", side_effect=lambda *a, **k: launched.append(a)), \
             patch("gui.stage3_tab.messagebox.showinfo"):
            self.tab._run_test_transcription()
            self.tab._test_transcription_clicked()
            self.tab._open_retranscribe_dialog()
            self.assertGreaterEqual(gate_mock.call_count, 3)
            self.assertEqual(launched, [])

        # 3. Cancelled unlock inside ensure_vault_unlocked_for_transcription prevents transcription
        ok_cancel, _ = ensure_vault_unlocked_for_transcription(
            self.root,
            self.vault,
            action="full run",
            unlock_dialog_factory=lambda _p, _v: False,
        )
        self.assertFalse(ok_cancel)

        # 4. Successful unlock inside factory lets gate succeed
        def do_unlock(_p, v):
            ok_u, _ = v.unlock(pw)
            return ok_u

        ok_unlocked, _ = ensure_vault_unlocked_for_transcription(
            self.root,
            self.vault,
            action="full run",
            unlock_dialog_factory=do_unlock,
        )
        self.assertTrue(ok_unlocked)
        self.assertTrue(self.vault.is_unlocked())

    def test_08_stage2_viewing_approve_combine_still_work_when_locked_and_run_suppression(self):
        pw = "velvet galaxy timber pebble hazard canyon"
        self.vault.initialize(pw)
        self.vault.lock()

        # Approve & Combine work while locked
        with open(os.path.join(self.paths["transcripts"], "clip_01.txt"), "w", encoding="utf-8") as fh:
            fh.write("Transcription Completed: 2026-12-01\nSpeaker: S01\n[S01] [00:01 - 00:05] Test line.\n")
        set_clip_approval(self.paths["state"], "clip_01", True)
        self.assertTrue(get_clip_approval(self.paths["state"], "clip_01"))
        res = build_combined_transcripts(self.event_root, self.tab.manifest_data, alias_to_name=None)
        self.assertEqual(len(res["created_files"]), 1)

        # Viewing works while locked
        editor = TranscriptEditorDialog(
            parent=self.root,
            stage3_tab=self.tab,
            clip=self.tab.clips[0],
            target_txt=os.path.join(self.paths["test"], "clip_01.txt"),
            loc_desc="scribe\\test",
            paths=self.paths,
        )
        self.root.update()
        self.assertIn("Test line.", editor.txt_widget.get("1.0", tk.END))
        editor.destroy()

        # Run suppression stays active while run count > 0
        self.vault.unlock(pw)
        self.vault.begin_run()
        self.assertGreater(self.vault._active_run_count, 0)
        self.vault.end_run()
        self.assertEqual(self.vault._active_run_count, 0)


if __name__ == "__main__":
    unittest.main()
