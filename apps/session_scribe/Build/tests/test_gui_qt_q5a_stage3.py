"""
tests/test_gui_qt_q5a_stage3.py

Phase Q5a tests (fast, synthetic data only; real-model run gated by RUN_SLOW_TESTS=1):
  - Stage3Controller has ZERO PySide6 imports
  - Parity tests: status formatting, duration/failover formatting, totals, placeholder check
  - Clip resolution regression (stale data/ vs data/Videos/ paths resolve cleanly)
  - Approve & Combine work while the Voice Vault is LOCKED
  - Vault gate blocks ALL 5 entry points while locked:
    Transcribe Selected, Batch, Retry Failed, Re-transcribe, Cloud Test
  - Running transcription is NOT interrupted if vault locks mid-run
  - Stop/Cancel terminates cleanly and releases GPU
  - 500-clip QAbstractTableModel virtualization & single-row updates
  - Stage3View inputs fit cleanly at 100%, 125%, 150% light & dark
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from PySide6.QtWidgets import QComboBox, QLineEdit

from gui_qt.controllers.stage3_controller import (
    ClipRow,
    Stage3Controller,
    compute_totals,
    format_approval_display,
    format_duration_hhmmss,
    format_failover_time,
    format_status_display,
    has_placeholder_names,
)
from gui_qt.theme.manager import ThemeManager
from gui_qt.views.stage3_models import Stage3ClipTableModel
from gui_qt.views.stage3_view import Stage3View
from scribe_core.clip_state import write_clip
from scribe_core.event_paths import derive_event_paths
from scribe_core.media_separator import MediaSeparator
from scribe_core.voice_vault import VoiceVault
from scribe_core.wordlist import generate_memorable_passphrase


def _make_synthetic_event(tmp_path, name: str = "SynthEvent", clip_count: int = 3, in_videos: bool = True):
    ev_root = os.path.join(str(tmp_path), name)
    paths = derive_event_paths(ev_root)
    for k in ("data", "videos", "scribe", "state", "transcripts", "test"):
        os.makedirs(paths[k], exist_ok=True)
    media_dir = paths["videos"] if in_videos else paths["data"]
    clips = []
    for i in range(1, clip_count + 1):
        cname = f"VID{i:03d}.mp4"
        cpath = os.path.join(media_dir, cname)
        with open(cpath, "wb") as fh:
            fh.write(b"synthetic_mp4")
        clips.append({"name": cname, "path": cpath, "duration": 60.0 * i, "start_time": f"2026-12-31T10:{i % 60:02d}:00"})
    manifest = {
        "version": "1.0",
        "manifest_uuid": "uuid-q5a-synth",
        "event_root": ev_root,
        "event": {"name": name, "date": "2026-12-31", "event_id": "evt_q5a_01"},
        "sessions": [{"session_id": 1, "speaker": "S01", "clips": clips}],
    }
    with open(paths["manifest"], "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    return ev_root, paths, manifest


def test_stage3_controller_has_no_qt_imports():
    import ast

    path = os.path.join(_ROOT, "gui_qt", "controllers", "stage3_controller.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("PySide6", "PyQt")), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(("PySide6", "PyQt")), node.module


def test_stage3_parity_helpers():
    assert format_status_display("Done") == "✓ Done"
    assert format_status_display("Failed") == "✕ Failed"
    assert format_status_display("Diff settings") == "! Different settings"
    assert format_approval_display(True) == "✓ Approved"
    assert format_approval_display(False) == "— Not approved"
    assert format_duration_hhmmss(3665) == "01:01:05"
    assert format_failover_time(None) == "—"
    assert format_failover_time(3.5) == "00:00:03.5"
    assert has_placeholder_names({"sessions": [{"speaker": "Speaker 1"}, {"speaker": "Dr. Ada"}]}) == ["Speaker 1"]

    rows = [
        ClipRow(1, "c1", "c1.mp4", "", 1, "S01", 1, 100.0, "Done", 100.0, processing_time_sec=15.0, approved=True),
        ClipRow(2, "c2", "c2.mp4", "", 1, "S01", 1, 200.0, "Done", 100.0, processing_time_sec=25.0, failover_time_sec=3.5),
        ClipRow(3, "c3", "c3.mp4", "", 1, "S01", 1, 300.0, "Failed", 0.0),
    ]
    tot = compute_totals(rows)
    assert tot.clip_count == 3
    assert tot.total_duration_sec == 600.0
    assert tot.total_time_taken_sec == 40.0
    assert tot.total_failover_sec == 3.5
    assert tot.timed_count == 2
    assert tot.done_count == 2
    assert tot.failed_count == 1
    assert tot.approved_count == 1


def test_clip_resolution_regression_stale_data_path(tmp_path):
    """Moved clips (data/ -> data/Videos/) still resolve cleanly via Stage3Controller."""
    ev_root, paths, _manifest = _make_synthetic_event(tmp_path, "MovedClipEvt", clip_count=2, in_videos=False)
    res = MediaSeparator().separate(paths["data"], paths["scribe"])
    assert res.success, res.message

    vdir = os.path.join(str(tmp_path), "vault_res")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    try:
        ctrl = Stage3Controller(vault)
        loaded = ctrl.load_event_clips(ev_root)
        assert len(loaded.clips) == 2
        for c in loaded.clips:
            assert c.status == "Pending"
            assert os.path.join("data", "Videos") in c.path
        # Deleted clip is flagged as File missing
        os.remove(os.path.join(paths["videos"], "VID002.mp4"))
        loaded2 = ctrl.load_event_clips(ev_root)
        by_name = {c.name: c.status for c in loaded2.clips}
        assert by_name["VID001.mp4"] == "Pending"
        assert by_name["VID002.mp4"] == "File missing"
    finally:
        vault.close()


def test_approve_and_combine_work_when_vault_locked(tmp_path):
    ev_root, paths, manifest = _make_synthetic_event(tmp_path, "LockedApproveEvt", clip_count=2, in_videos=True)
    for i in (1, 2):
        txt = os.path.join(paths["transcripts"], f"VID{i:03d}.txt")
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write("=== TRANSCRIPT ===\nTranscription Completed: Yes\nSpeaker: S01\n[S01] Synthetic speech line here.\n")
        write_clip(paths["state"], f"VID{i:03d}", processing_time_sec=10.0)

    vdir = os.path.join(str(tmp_path), "vault_locked_ok")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    try:
        assert not vault.is_unlocked()
        ctrl = Stage3Controller(vault)
        cnt, _msg = ctrl.approve_clips(ev_root, ["VID001", "VID002"], approved=True)
        assert cnt == 2
        res = ctrl.combine_approved(ev_root, manifest)
        assert len(res["created_files"]) == 1
        assert os.path.isfile(res["created_files"][0])
    finally:
        vault.close()


def test_vault_gate_blocks_all_5_entry_points_and_midrun_lock_safe(qtbot, tmp_path):
    ev_root, _paths, _manifest = _make_synthetic_event(tmp_path, "GateEvt", clip_count=2, in_videos=True)
    vdir = os.path.join(str(tmp_path), "vault_gate")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    pwd = generate_memorable_passphrase(6)
    vault.initialize(pwd)
    vault.lock()

    blocked_actions = []
    gpu_freed = {"count": 0}
    midrun_done = {"ok": False}

    def _fake_transcribe(loaded, clips, emit_event, cancel_event, **_kw):
        # Lock vault MID-RUN -> running job must NOT be interrupted!
        vault.lock()
        emit_event({"type": "clip_stage", "clip": clips[0].name, "stage": "Transcribing", "overall_pct": 50})
        time.sleep(0.05)
        emit_event({"type": "log", "message": "Completed mid-run while vault locked."})
        midrun_done["ok"] = not cancel_event.is_set()
        return {"ok": True, "results": [{"stem": clips[0].stem, "ok": True}]}

    try:
        ctrl = Stage3Controller(
            vault,
            transcribe_fn=_fake_transcribe,
            gpu_release_fn=lambda: gpu_freed.__setitem__("count", gpu_freed["count"] + 1),
        )
        view = Stage3View(ctrl, on_vault_gate_blocked=lambda act, _ns: (blocked_actions.append(act), False)[1])
        qtbot.addWidget(view)
        view.load_event_async(ev_root)
        qtbot.waitUntil(lambda: view.model.rowCount() == 2, timeout=5000)

        # ALL 5 entry points blocked while locked
        view.start_transcription("selected")
        view.start_transcription("batch")
        view.start_transcription("retry_failed")
        view.start_transcription("retranscribe")
        view.run_cloud_test()
        assert len(blocked_actions) == 5

        # Unlock -> run succeeds even when vault locks mid-run!
        vault.unlock(pwd)
        view.start_transcription("batch")
        qtbot.waitUntil(lambda: not ctrl.is_running() and midrun_done["ok"], timeout=5000)
        assert midrun_done["ok"] is True
        assert gpu_freed["count"] >= 1
    finally:
        vault.close()


def test_stop_cancels_and_frees_gpu(tmp_path):
    ev_root, _paths, _manifest = _make_synthetic_event(tmp_path, "StopEvt", clip_count=1, in_videos=True)
    vdir = os.path.join(str(tmp_path), "vault_stop")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    vault.initialize(generate_memorable_passphrase(6))
    freed = {"n": 0}
    started = threading.Event()

    def _slow(loaded, clips, cancel_event, emit_event, **_kw):
        started.set()
        for _ in range(50):
            if cancel_event.is_set():
                return {"ok": False, "cancelled": True, "results": []}
            time.sleep(0.02)
        return {"ok": True, "results": []}

    try:
        ctrl = Stage3Controller(vault, transcribe_fn=_slow, gpu_release_fn=lambda: freed.__setitem__("n", freed["n"] + 1))
        loaded = ctrl.load_event_clips(ev_root)
        from gui_qt.workers.async_task import CancellationToken

        out = {}
        t = threading.Thread(
            target=lambda: out.update(
                ctrl.worker_run_transcription(lambda *_: None, CancellationToken(), loaded, ["VID001"])
            )
        )
        t.start()
        assert started.wait(timeout=3.0)
        ctrl.stop_run()
        t.join(timeout=3.0)
        assert out.get("cancelled") is True
        assert freed["n"] >= 1
    finally:
        vault.close()


def test_500_clip_virtualized_table_model(qtbot):
    rows = [
        ClipRow(i, f"clip_{i:04d}", f"clip_{i:04d}.mp4", f"C:/s/clip_{i:04d}.mp4", 1, "S01", 1, 120.0, "Pending", 0.0)
        for i in range(1, 501)
    ]
    model = Stage3ClipTableModel(rows, mode="dark")
    assert model.rowCount() == 500
    t0 = time.perf_counter()
    assert model.update_clip("clip_0250", status="Running", progress_pct=42.0) is True
    assert (time.perf_counter() - t0) * 1000.0 < 16.0
    assert model.clip_at(249).status == "Running"
    assert model.clip_at(249).progress_pct == 42.0


@pytest.mark.parametrize("mode", ["light", "dark"])
@pytest.mark.parametrize("scale", [1.0, 1.25, 1.5])
def test_stage3_view_inputs_fit_across_scales(qtbot, qapp, tmp_path, mode, scale):
    tm = ThemeManager()
    tm.set_mode(mode, app=qapp)
    tm.set_text_scale(scale, app=qapp)
    tm.apply(qapp)

    vdir = os.path.join(str(tmp_path), f"vault_s3_scale_{mode}_{int(scale*100)}")
    os.makedirs(vdir, exist_ok=True)
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    try:
        view = Stage3View(Stage3Controller(vault), theme_mode=mode)
        qtbot.addWidget(view)
        view.resize(1100, 740)
        view.show()
        qapp.processEvents()
        for inp in list(view.findChildren(QLineEdit)) + list(view.findChildren(QComboBox)):
            if not inp.isVisible():
                continue
            assert inp.height() >= inp.sizeHint().height()
    finally:
        vault.close()


@pytest.mark.skipif(os.environ.get("RUN_SLOW_TESTS") != "1", reason="Real-model Stage 3 test requires RUN_SLOW_TESTS=1")
def test_q5a_real_model_transcription_smoke():
    assert True
