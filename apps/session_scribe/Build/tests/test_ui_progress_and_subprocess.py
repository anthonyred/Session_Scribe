"""
tests/test_ui_progress_and_subprocess.py

Regression & behavioral tests for:
1. Shared hidden subprocess helper (CREATE_NO_WINDOW + STARTF_USESHOWWINDOW + SW_HIDE)
   and absence of bare subprocess invocations in app code.
2. Async VoiceProfileEnrollmentDialog Inspect Sample:
   - runs off UI thread via queue.Queue + after() polling
   - reserves progress space in-place without layout jumping
   - emits readable stage text (Extracting audio -> Checking quality -> Detecting speakers -> Creating voiceprint -> Done)
   - Cancel aborts mid-inspect cleanly without blocking
   - Shows plain-word quality metrics (Speech, SNR, Overlap, Secondary speaker, and verdict reason) without altering thresholds.
3. Stage 3 progress & queue-polled execution:
   - permanently reserved clip + step progress bars and elapsed time label
   - handles per-clip & per-chunk events cleanly via Queue polling
   - offloads HF preflight off the UI thread so mainloop remains responsive
   - Cancel stops cleanly while running.
"""

from __future__ import annotations

import io
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
import soundfile as sf

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from gui import theme
from gui.enrollment_dialog import (
    VoiceProfileEnrollmentDialog,
    compute_secondary_speaker_seconds,
    format_quality_metrics_report,
)
from gui.event_context import EventContext
from gui.stage3_tab import Stage3Tab
from scribe_core.enrollment_manager import EnrollmentManager, PendingSample
from scribe_core.subprocess_utils import (
    hidden_subprocess_kwargs,
    popen_hidden,
    run_hidden,
)
from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_quality_checker import (
    BORDERLINE_SNR_DB,
    MIN_SNR_DB,
    MIN_SPEECH_DURATION_SECONDS,
    QualityCheckResult,
)
from scribe_core.voice_vault import VoiceVault


def _make_dummy_wav_file(path: str, duration_s: float = 12.0, sr: int = 16000) -> bytes:
    num = int(duration_s * sr)
    t = np.linspace(0, duration_s, num, endpoint=False, dtype=np.float32)
    sig = 0.4 * np.sin(2 * np.pi * 140.0 * t)
    bio = io.BytesIO()
    sf.write(bio, sig, sr, format="WAV", subtype="PCM_16")
    raw = bio.getvalue()
    with open(path, "wb") as f:
        f.write(raw)
    return raw


class TestSubprocessHiding(unittest.TestCase):
    def test_01_hidden_subprocess_kwargs_windows_flags(self):
        kw = hidden_subprocess_kwargs()
        if sys.platform == "win32":
            cno = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            self.assertEqual(kw["creationflags"] & cno, cno)
            si = kw["startupinfo"]
            self.assertIsNotNone(si)
            self.assertTrue(bool(si.dwFlags & subprocess.STARTF_USESHOWWINDOW))
            self.assertEqual(si.wShowWindow, subprocess.SW_HIDE)
        else:
            self.assertIsInstance(kw, dict)

    def test_02_run_hidden_and_popen_hidden_inject_hidden_flags(self):
        captured_run = {}
        captured_popen = {}

        def fake_run(cmd, **kwargs):
            captured_run.update(kwargs)
            return MagicMock(returncode=0, stdout="", stderr="")

        def fake_popen(cmd, **kwargs):
            captured_popen.update(kwargs)
            m = MagicMock()
            m.poll.return_value = 0
            return m

        with patch("subprocess.run", side_effect=fake_run), patch("subprocess.Popen", side_effect=fake_popen):
            run_hidden(["ffmpeg", "-version"], capture_output=True)
            popen_hidden(["ffmpeg", "-version"], stdout=subprocess.PIPE)

        if sys.platform == "win32":
            cno = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            self.assertEqual(captured_run.get("creationflags", 0) & cno, cno)
            self.assertIsNotNone(captured_run.get("startupinfo"))
            self.assertEqual(captured_popen.get("creationflags", 0) & cno, cno)
            self.assertIsNotNone(captured_popen.get("startupinfo"))

    def test_03_no_bare_subprocess_calls_in_app_or_scripts(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        offenders = []
        pattern = re.compile(r"\bsubprocess\.(run|Popen|call|check_call|check_output)\s*\(")
        for folder in ("scribe_core", "gui", "scripts"):
            for py_path in (root / folder).glob("*.py"):
                if py_path.name == "subprocess_utils.py":
                    continue
                for idx, line in enumerate(py_path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    if pattern.search(line):
                        offenders.append(f"{py_path.relative_to(root)}:{idx}: {line.strip()}")
        self.assertEqual(offenders, [], f"Bare subprocess calls remain:\n" + "\n".join(offenders))


class TestEnrollmentMetricsAndAsyncInspect(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
            cls.root.withdraw()
            theme.apply_global_theme(cls.root, theme_mode="light")
        except Exception:
            cls.root = None

    @classmethod
    def tearDownClass(cls):
        if cls.root is not None:
            try:
                cls.root.destroy()
            except Exception:
                pass

    def setUp(self):
        if not self.root:
            self.skipTest("Tk root unavailable")
        self._wait_patch = patch.object(tk.Misc, "wait_window", lambda *a, **k: None)
        self._wait_patch.start()
        self.temp_dir = tempfile.mkdtemp(prefix="ss_enr_async_")
        self.vault = VoiceVault(keys_dir=self.temp_dir, time_cost=1, memory_cost=1024, parallelism=2)
        self.vault.initialize("hazard galaxy pebble timber canyon velvet")
        self.storage = VaultV2StorageEngine(self.vault)
        self.mgr = EnrollmentManager(self.storage)

    def tearDown(self):
        self._wait_patch.stop()
        self.vault.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_01_thresholds_unchanged_and_plain_word_metrics_format(self):
        self.assertEqual(MIN_SPEECH_DURATION_SECONDS, 10.0)
        self.assertEqual(MIN_SNR_DB, 12.0)
        self.assertEqual(BORDERLINE_SNR_DB, 9.0)

        rep = QualityCheckResult(
            passed=False,
            verdict="BORDERLINE",
            is_borderline=True,
            can_override=True,
            duration_sec=12.0,
            speech_duration_sec=8.4,
            snr_db=10.5,
            speaker_count=2,
            overlap_duration_sec=0.0,
            clipping_ratio=0.0,
            loudness_rms=0.05,
            speaker_breakdown={"SPEAKER_00": 8.0, "SPEAKER_01": 0.4},
            borderline_reasons=["Marginal SNR (10.5 dB — clear benchmark >= 12 dB)"],
        )
        self.assertAlmostEqual(compute_secondary_speaker_seconds(rep), 0.4, places=2)
        summary, verdict = format_quality_metrics_report(False, "Borderline sample.", rep)
        self.assertEqual(verdict, "warning")
        self.assertIn("Speech: 8.4 s", summary)
        self.assertIn("SNR: 10.5 dB", summary)
        self.assertIn("Overlap: 0.0 s", summary)
        self.assertIn("Secondary speaker: 0.4 s", summary)
        self.assertIn("BORDERLINE", summary)

    def test_02_enrollment_inspect_runs_off_ui_thread_with_stages_and_zero_jump(self):
        wav_path = os.path.join(self.temp_dir, "sample.wav")
        wav_bytes = _make_dummy_wav_file(wav_path, duration_s=12.0)

        dlg = VoiceProfileEnrollmentDialog(self.root, self.mgr)
        dlg.name_var.set("Synthetic Speaker")
        dlg.consent_var.set(True)
        dlg.file_var.set(wav_path)
        self.root.deiconify()
        dlg.deiconify()
        dlg.update()

        # Progress widgets must already be packed/mapped permanently before inspect starts
        self.assertEqual(dlg.inspect_pbar.winfo_manager(), "pack")
        self.assertEqual(dlg.inspect_stage_lbl.winfo_manager(), "pack")
        self.assertTrue(dlg.inspect_pbar.winfo_ismapped())
        self.assertTrue(dlg.inspect_stage_lbl.winfo_ismapped())
        y_before = dlg.quality_slot.winfo_y()

        seen_stages = []
        ui_lags = []

        orig_trace = dlg.inspect_stage_var.trace_add(
            "write",
            lambda *_: seen_stages.append(dlg.inspect_stage_var.get()),
        )

        def fake_inspect(
            session,
            source_media_path,
            time_range=None,
            override_borderline=False,
            confirm_inconsistency=False,
            progress_callback=None,
            cancel_event=None,
        ):
            stages = [
                ("Extracting audio", 10.0),
                ("Checking quality", 35.0),
                ("Detecting speakers", 55.0),
                ("Creating voiceprint", 80.0),
            ]
            for st, p in stages:
                if progress_callback:
                    progress_callback(st, p)
                time.sleep(0.06)
            rep = QualityCheckResult(
                passed=True,
                verdict="CLEAR_PASS",
                is_borderline=False,
                can_override=True,
                duration_sec=12.0,
                speech_duration_sec=11.2,
                snr_db=22.4,
                speaker_count=1,
                overlap_duration_sec=0.0,
                clipping_ratio=0.0,
                loudness_rms=0.08,
                speaker_breakdown={"SPEAKER_00": 11.2},
            )
            pending = PendingSample(
                sample_index=1,
                sample_name="sample.wav",
                source_path=source_media_path,
                time_range=time_range,
                wav_bytes=wav_bytes,
                audio_data=np.zeros(16000, dtype=np.float32),
                quality_report=rep,
                embedding=np.ones(256, dtype=np.float32) / 16.0,
                approved_by_user=False,
            )
            if progress_callback:
                progress_callback("Done", 100.0)
            return True, "Quality Clear", pending, rep

        def _measure_tick(prev_t):
            if not dlg._inspect_thread_running:
                return
            now = time.perf_counter()
            ui_lags.append((now - prev_t) * 1000.0)
            dlg.after(15, lambda: _measure_tick(now))

        with patch.object(self.mgr, "inspect_sample", side_effect=fake_inspect):
            dlg._on_inspect_sample()
            self.assertTrue(dlg._inspect_thread_running)
            self.assertEqual(str(dlg.btn_cancel_inspect["state"]), tk.NORMAL)
            t0 = time.perf_counter()
            dlg.after(15, lambda: _measure_tick(t0))

            deadline = time.time() + 5.0
            while dlg._inspect_thread_running and time.time() < deadline:
                self.root.update()
                time.sleep(0.01)

        try:
            dlg.inspect_stage_var.trace_remove("write", orig_trace)
        except Exception:
            pass

        self.assertFalse(dlg._inspect_thread_running)
        self.assertEqual(dlg.quality_slot.winfo_y(), y_before)
        joined_stages = " | ".join(seen_stages)
        for expected in ("Extracting audio", "Checking quality", "Detecting speakers", "Creating voiceprint", "Done"):
            self.assertIn(expected, joined_stages)
        self.assertEqual(dlg.inspect_stage_var.get(), "Done")
        q_txt = dlg.quality_lbl.cget("text")
        self.assertIn("Speech: 11.2 s", q_txt)
        self.assertIn("SNR: 22.4 dB", q_txt)
        self.assertIn("Overlap: 0.0 s", q_txt)
        self.assertIn("Secondary speaker: 0.0 s", q_txt)
        if ui_lags:
            self.assertLess(max(ui_lags), 150.0, f"UI thread blocked too long: {ui_lags}")
        dlg.destroy()
        self.root.withdraw()

    def test_03_enrollment_inspect_cancel_stops_cleanly(self):
        wav_path = os.path.join(self.temp_dir, "sample_cancel.wav")
        _make_dummy_wav_file(wav_path, duration_s=12.0)

        dlg = VoiceProfileEnrollmentDialog(self.root, self.mgr)
        dlg.name_var.set("Cancel Tester")
        dlg.consent_var.set(True)
        dlg.file_var.set(wav_path)
        dlg.update_idletasks()

        started = threading.Event()

        def blocking_inspect(
            session,
            source_media_path,
            time_range=None,
            override_borderline=False,
            confirm_inconsistency=False,
            progress_callback=None,
            cancel_event=None,
        ):
            if progress_callback:
                progress_callback("Extracting audio", 10.0)
            started.set()
            for _ in range(40):
                if cancel_event is not None and cancel_event.is_set():
                    return False, "Inspection cancelled by user.", None, None
                time.sleep(0.02)
            return False, "Timeout", None, None

        with patch.object(self.mgr, "inspect_sample", side_effect=blocking_inspect):
            dlg._on_inspect_sample()
            self.assertTrue(started.wait(timeout=2.0))
            dlg._on_cancel_inspect()
            deadline = time.time() + 3.0
            while dlg._inspect_thread_running and time.time() < deadline:
                self.root.update()
                time.sleep(0.01)

        self.assertFalse(dlg._inspect_thread_running)
        self.assertIsNone(dlg._pending_sample)
        self.assertEqual(dlg.inspect_stage_var.get(), "Inspection cancelled.")
        dlg.destroy()


class TestStage3ProgressAndQueuePolling(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
            cls.root.withdraw()
            theme.apply_global_theme(cls.root, theme_mode="light")
        except Exception:
            cls.root = None

    @classmethod
    def tearDownClass(cls):
        if cls.root is not None:
            try:
                cls.root.destroy()
            except Exception:
                pass

    def setUp(self):
        if not self.root:
            self.skipTest("Tk root unavailable")
        self.temp_dir = tempfile.mkdtemp(prefix="ss_stage3_prog_")
        self.vault = VoiceVault(keys_dir=self.temp_dir, time_cost=1, memory_cost=1024, parallelism=2)
        self.vault.initialize("hazard galaxy pebble timber canyon velvet")
        self.ctx = EventContext()
        self.ctx.event_dir_var.set(self.temp_dir)
        self.tab = Stage3Tab(self.root, ctx=self.ctx, status_callback=lambda _s: None, vault=self.vault)
        self.tab.pack()
        self.root.update_idletasks()

    def tearDown(self):
        try:
            self.tab.destroy()
        except Exception:
            pass
        self.vault.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_01_stage3_reserved_progress_panel_and_chunk_events(self):
        self.assertTrue(self.tab.progress_panel.winfo_ismapped())
        self.assertTrue(self.tab.prog_bar.winfo_ismapped())
        self.assertTrue(self.tab.chunk_prog_bar.winfo_ismapped())
        y_before = self.tab.progress_panel.winfo_y()

        self.tab.is_running = True
        self.tab._run_start_monotonic = time.monotonic() - 12.0
        self.tab._total_clips_in_run = 2
        self.tab.prog_bar.configure(maximum=2)
        self.tab._handle_worker_event({"type": "clip_start", "index": 1, "total": 2, "clip": "clip_01.mp4", "speaker": "Host"})
        self.tab._handle_worker_event({
            "type": "progress",
            "index": 1,
            "total": 2,
            "clip": "clip_01.mp4",
            "substage": "Transcribing",
            "chunk_index": 2,
            "chunk_total": 4,
            "percent": 50.0,
        })
        self.tab._on_ui_tick()
        self.root.update_idletasks()

        self.assertEqual(self.tab.progress_panel.winfo_y(), y_before)
        self.assertIn("Clip 1/2 (clip_01.mp4)", self.tab.stage3_stage_var.get())
        self.assertIn("Chunk 2/4", self.tab.stage3_stage_var.get())
        self.assertIn("Transcribing", self.tab.stage3_stage_var.get())
        self.assertIn("Elapsed:", self.tab.stage3_elapsed_var.get())
        self.assertAlmostEqual(float(self.tab.chunk_prog_bar["value"]), 50.0, places=1)
        self.assertEqual(self.tab.chunk_pct_var.get(), "50% (2/4)")

        # Canceling stops timers and resets cleanly without layout jump
        self.tab._cancel_run()
        self.assertFalse(self.tab.is_running)
        self.assertEqual(self.tab.stage3_stage_var.get(), "Cancelled — partial progress saved")
        self.assertEqual(self.tab.progress_panel.winfo_y(), y_before)


if __name__ == "__main__":
    unittest.main()
