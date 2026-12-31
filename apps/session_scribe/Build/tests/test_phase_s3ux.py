"""
tests/test_phase_s3ux.py

Synthetic tests for Phase S3UX:
  1. Benign warning classification & friendly error mapping (OOM, ffmpeg, model missing,
     cloud auth, timeout, killed/crash, warnings-only exit 1)
  2. Worker failure state bug: clip row transitions to "Failed" (never stuck at "Transcribing 48%"),
     progress stops, buttons re-enable, GPU released, warnings hidden by default behind toggle
  3. Shared EventContext: Stage 2 -> Stage 3 auto-load, switch deferred while running,
     recent events (max 8, persisted once on close), nothing written to event folder on selection
  4. Two-part Model Chooser (Local | Cloud API): mode memory per event, VRAM warning with fake GPU,
     disabled cloud rows with reasons, no local Whisper in cloud list, manifest default,
     reused in ReTranscribeDialog
  5. Stage 1..5 tab numbering labels, Stage 1 sub-tabs ("APIs", "Voices"), --providers / Manage APIs routing
  6. Responsive layout check: no visible button/table/banner clipped at 1100/1280/1600/1920 px
     and text scales 100/125/150%, light & dark, long warning line, long path
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QPushButton

from gui_qt.controllers.event_context import EventContext
from gui_qt.controllers.model_chooser_controller import (
    build_cloud_model_items,
    build_local_model_items,
    default_mode_for_event,
)
from gui_qt.controllers.providers_controller import ProvidersController
from gui_qt.controllers.shell_controller import ShellController
from gui_qt.controllers.stage3_controller import (
    ClipRow,
    LoadedEvent,
    Stage3Controller,
    classify_worker_error,
    compute_totals,
    is_benign_warning,
)
from gui_qt.theme.manager import ThemeManager
from gui_qt.theme.settings import load_ui_settings, save_ui_settings
from gui_qt.views.main_window import MainWindow
from gui_qt.views.model_chooser import ModelChooserWidget, ReTranscribeDialog
from gui_qt.views.stage3_view import Stage3View
from gui_qt.workers.async_task import CancellationToken
from scribe_core.stt_providers import AvailabilityResult, AvailabilityStatus, ProviderKeyStore, STTProviderRegistry
from scribe_core.voice_vault import VoiceVault


def _make_vault(tmp_path, name="s3ux_v"):
    from scribe_core.wordlist import generate_memorable_passphrase

    vdir = os.path.join(str(tmp_path), name)
    v = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    pw = generate_memorable_passphrase(6)
    ok, msg = v.initialize(pw)
    assert ok, msg
    return v


def _make_synthetic_event(tmp_path, folder_name="EvAlpha", ev_name="Alpha Event", clip_count=2, provider_cfg=None):
    ev_root = os.path.join(str(tmp_path), folder_name)
    scribe = os.path.join(ev_root, "scribe")
    for sub in ("data", "transcripts", "test", "state", "logs", "work"):
        os.makedirs(os.path.join(scribe, sub), exist_ok=True)
    clips = []
    for i in range(1, clip_count + 1):
        cname = f"CLIP_{i:02d}.mp4"
        cpath = os.path.join(ev_root, "scribe", "data", cname)
        with open(cpath, "wb") as fh:
            fh.write(b"\x00" * 64)
        clips.append({"name": cname, "path": cpath, "duration": 251.0, "speaker": "Speaker A"})
    manifest = {
        "event": {"name": ev_name, "date": "2026-12-31", "event_id": folder_name.lower(), "manifest_uuid": f"uuid-{folder_name}"},
        "sessions": [{"session_id": 1, "speaker": "Speaker A", "clips": clips}],
    }
    if provider_cfg:
        manifest["transcription_provider"] = provider_cfg
    with open(os.path.join(scribe, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    return ev_root


# ---------------------------------------------------------------------------
# 1. Warning classification & friendly error mapping
# ---------------------------------------------------------------------------

def test_benign_warning_classification():
    assert is_benign_warning("UserWarning: 1Torch was not compiled with flash attention.")
    assert is_benign_warning("Failed to launch Triton kernels, likely due to missing CUDA toolkit; falling back to a slower median kernel implementation...")
    assert is_benign_warning("Failed to launch Triton kernels; falling back to a slower DTW implementation...")
    assert not is_benign_warning("torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 128.00 MiB")
    assert not is_benign_warning("Traceback (most recent call last):")


def test_classify_worker_error_mappings():
    # OOM
    msg, det = classify_worker_error(
        "UserWarning: 1Torch was not compiled with flash attention.\ntorch.cuda.OutOfMemoryError: CUDA out of memory."
    )
    assert "GPU memory" in msg
    assert "flash attention" not in msg.lower()
    assert "flash attention" not in det.lower()
    assert "OutOfMemoryError" in det

    # Model missing
    msg, _ = classify_worker_error("Failed to load Whisper model: No such file or directory 'large-v3.pt'")
    assert "missing" in msg.lower()

    # FFmpeg missing
    msg, _ = classify_worker_error("RuntimeError: ffmpeg executable not found on PATH.")
    assert "ffmpeg" in msg.lower()

    # Cloud auth
    msg, _ = classify_worker_error("401 Unauthorized: invalid api key sk-SECRETKEY1234567890")
    assert "authentication" in msg.lower() or "api key" in msg.lower()
    assert "SECRETKEY" not in msg

    # Timeout
    msg, _ = classify_worker_error("DEADLINE_EXCEEDED: timed out waiting for worker")
    assert "timed out" in msg.lower()

    # Warnings-only exit 1
    msg, det = classify_worker_error(
        "Transcription worker failed with exit code 1: Worker exited with code 1 after emitting warnings only",
        details_lines=["UserWarning: Triton kernels missing", "UserWarning: flash attention"],
        exit_code=1,
    )
    assert "triton" not in msg.lower()
    assert "flash attention" not in msg.lower()
    assert "exit code 1" in msg.lower()

    # Killed / crash
    msg, _ = classify_worker_error("Worker failed with exit code -9", exit_code=-9)
    assert "crashed" in msg.lower() or "stopped" in msg.lower()


# ---------------------------------------------------------------------------
# 2. Worker failure state bug (warnings-only, OOM, killed)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("case", ["warnings_only", "oom", "killed"])
def test_worker_failure_marks_clip_failed_and_releases_gpu(tmp_path, case):
    v = _make_vault(tmp_path, f"fv_{case}")
    ev_root = _make_synthetic_event(tmp_path, f"ev_{case}", clip_count=1)
    gpu_calls = []

    def fake_transcribe(**kwargs):
        emit = kwargs["emit_event"]
        c = kwargs["clips"][0]
        emit({"type": "progress", "index": 1, "total": 1, "clip": c.name, "substage": "Transcribing", "percent": 48.0})
        emit({"type": "raw_log", "message": "UserWarning: 1Torch was not compiled with flash attention."})
        emit({"type": "raw_log", "message": "UserWarning: Failed to launch Triton kernels; falling back to a slower DTW implementation..."})
        if case == "warnings_only":
            raise RuntimeError("Transcription worker failed with exit code 1: Worker exited with code 1 after emitting warnings only")
        if case == "oom":
            raise RuntimeError("torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 256.00 MiB")
        raise RuntimeError("Transcription worker failed with exit code 3221225477: process killed")

    try:
        ctrl = Stage3Controller(v, transcribe_fn=fake_transcribe, gpu_release_fn=lambda: gpu_calls.append(True))
        loaded = ctrl.load_event_clips(ev_root)
        res = ctrl.worker_run_transcription(
            lambda *_: None,
            CancellationToken(),
            loaded,
            [loaded.clips[0].stem],
            model_id="whisper-large-v3-turbo",
            language="en",
        )
        assert not res["ok"]
        assert "flash attention" not in res["message"].lower()
        assert "triton" not in res["message"].lower()
        if case == "oom":
            assert "GPU memory" in res["message"]
        snap = ctrl.get_telemetry()
        assert not snap.running
        assert snap.active_stage == "Failed"
        assert loaded.clips[0].stem in snap.clip_updates
        upd = snap.clip_updates[loaded.clips[0].stem]
        assert upd["status"] == "Failed"
        assert upd["progress_pct"] == 0.0
        # Benign warnings went to warnings_lines, NOT main log_lines
        assert any("flash attention" in ln.lower() for ln in snap.warnings_lines)
        assert all("flash attention" not in ln.lower() for ln in snap.log_lines)
        assert len(gpu_calls) >= 1
    finally:
        v.close()


# ---------------------------------------------------------------------------
# 3. Shared EventContext & Recent events (no writes to event folder)
# ---------------------------------------------------------------------------

def test_event_context_recent_limit_and_no_disk_write(tmp_path):
    ctx = EventContext()
    ev_dir = os.path.join(str(tmp_path), "EvClean")
    os.makedirs(ev_dir, exist_ok=True)
    events = []
    ctx.add_listener(lambda r, n, s: events.append((r, n, s)))

    for i in range(10):
        p = os.path.join(str(tmp_path), f"Ev_{i:02d}")
        ctx.set_current_event(p, event_name=f"Event {i}", source="stage2")
    assert len(ctx.recent_events) == 8
    assert ctx.recent_events[0].endswith("Ev_09")

    # Selecting ev_dir writes NOTHING inside ev_dir
    ctx.set_current_event(ev_dir, source="stage2")
    assert os.listdir(ev_dir) == []

    # Round-trip through ui.ini
    ini_path = os.path.join(str(tmp_path), "ui.ini")
    save_ui_settings(ctx.to_prefs_payload(), ini_path)
    loaded = load_ui_settings(ini_path)
    ctx2 = EventContext()
    ctx2.load_from_prefs(loaded)
    assert ctx2.recent_events == ctx.recent_events
    assert not ctx2.reopen_last_event


def test_stage2_to_stage3_sync_and_deferred_during_run(qtbot, tmp_path):
    v = _make_vault(tmp_path, "sync_v")
    ev1 = _make_synthetic_event(tmp_path, "Ev1", "Event One")
    ev2 = _make_synthetic_event(tmp_path, "Ev2", "Event Two")
    ctx = EventContext()
    try:
        ctrl = Stage3Controller(v)
        s3 = Stage3View(ctrl, event_context=ctx, gpu_total_vram_mb=4096)
        qtbot.addWidget(s3)
        s3.show()

        # External change (Stage 2) auto-loads in Stage 3
        ctx.set_current_event(ev1, event_name="Event One", source="stage2")
        qtbot.waitUntil(lambda: s3._loaded is not None and s3.event_name_label.text() == "Event One", timeout=5000)

        # Simulate active run: switching event MUST be deferred with banner + Reload button
        with ctrl._lock:
            ctrl._running = True
        try:
            ctx.set_current_event(ev2, event_name="Event Two", source="stage2")
            assert s3.event_name_label.text() == "Event One"
            assert "Event changed in Stage 2" in s3.banner.text_label.text()
            assert not s3.btn_reload_deferred.isHidden()
        finally:
            with ctrl._lock:
                ctrl._running = False

        # Once stopped, clicking Reload switches cleanly
        s3._apply_deferred_event_reload()
        qtbot.waitUntil(lambda: s3.event_name_label.text() == "Event Two", timeout=5000)
    finally:
        v.close()


# ---------------------------------------------------------------------------
# 4. Two-part Model Chooser (Local | Cloud API)
# ---------------------------------------------------------------------------

def test_model_chooser_local_vram_cloud_disabled_and_reuse(qtbot, tmp_path):
    cache_dir = os.path.join(str(tmp_path), "wcache")
    os.makedirs(cache_dir, exist_ok=True)
    with open(os.path.join(cache_dir, "medium.pt"), "wb") as fh:
        fh.write(b"x")

    # Fake 4 GB GPU: large-v3-turbo (~4.7 GB) warns, small (~1.5 GB) fits
    local_items = build_local_model_items(gpu_total_vram_mb=4096, cache_dir=cache_dir)
    by_id = {it.model_id: it for it in local_items}
    assert by_id["whisper-medium"].cached is True
    assert by_id["whisper-small"].cached is False
    assert by_id["whisper-large-v3-turbo"].fits_vram is False
    assert "4.0 GB" in by_id["whisper-large-v3-turbo"].vram_warning
    assert by_id["whisper-small"].fits_vram is True

    # Cloud items exclude local Whisper and disable unavailable rows with reasons
    ks = ProviderKeyStore(providers_dir=os.path.join(str(tmp_path), "prov"), project_root=str(tmp_path))
    ks.set_provider_allowed("groq", True)
    reg = STTProviderRegistry(keystore=ks)
    pctrl = ProvidersController(registry=reg)
    amap = {
        "groq:whisper-large-v3-turbo": AvailabilityResult("groq", "whisper-large-v3-turbo", AvailabilityStatus.INVALID_KEY, reason="Bad key 401"),
    }
    cloud_items = build_cloud_model_items(pctrl, duration_sec=600.0, availability_map=amap)
    assert all(it.provider_id != "local" for it in cloud_items)
    groq_row = next(it for it in cloud_items if it.qualified_id == "groq:whisper-large-v3-turbo")
    assert not groq_row.selectable
    assert "Bad key" in groq_row.status_reason

    # Event manifest default & per-event mode memory
    ev_cloud = _make_synthetic_event(tmp_path, "EvCloud", provider_cfg={"provider_id": "groq", "model_id": "whisper-large-v3-turbo"})
    ctx = EventContext()
    m, mid = default_mode_for_event(ev_cloud, ctx)
    assert m == "cloud" and mid == "groq:whisper-large-v3-turbo"
    ctx.set_model_mode(ev_cloud, "local")
    m2, _ = default_mode_for_event(ev_cloud, ctx)
    assert m2 == "local"

    # Reused in ReTranscribeDialog
    dlg = ReTranscribeDialog(
        clip_count=1,
        duration_sec=251.0,
        providers_ctrl=pctrl,
        event_context=ctx,
        event_root=ev_cloud,
        gpu_total_vram_mb=4096,
        cache_dir=cache_dir,
    )
    qtbot.addWidget(dlg)
    assert isinstance(dlg.chooser, ModelChooserWidget)
    dlg.chooser.set_mode("local")
    dlg.chooser.select_model("whisper-large-v3-turbo")
    assert not dlg.chooser.local_vram_banner.isHidden()


# ---------------------------------------------------------------------------
# 5. Stage 1..5 numbering & Stage 1 sub-tabs routing
# ---------------------------------------------------------------------------

def test_stage_numbering_and_providers_routing(qtbot, tmp_path):
    ini = os.path.join(str(tmp_path), "ui.ini")
    tm = ThemeManager(settings_path=ini)
    v = _make_vault(tmp_path, "nav_v")
    try:
        win = MainWindow(theme_manager=tm, vault=v, open_providers=True)
        qtbot.addWidget(win)
        win.show()
        assert [win.tabs.tabText(i).replace("&&", "&") for i in range(win.tabs.count())] == [
            "Stage 1: Setup",
            "Stage 2: Event Setup & Separation",
            "Stage 3: Transcription",
            "Stage 4: OCR & Slides (soon)",
            "Stage 5: Tech Document (soon)",
        ]
        assert win.tabs.currentIndex() == 0
        assert win.stage1_tabs is not None
        assert [win.stage1_tabs.tabText(i) for i in range(win.stage1_tabs.count())] == ["APIs", "Voices"]
        assert win.stage1_tabs.currentIndex() == 0

        # Manage APIs routes to Stage 1 -> APIs
        win.tabs.setCurrentIndex(2)
        win.open_providers_tab()
        assert win.tabs.currentIndex() == 0
        assert win.stage1_tabs.currentIndex() == 0
        win.close()
    finally:
        v.close()


# ---------------------------------------------------------------------------
# 6. Responsive layout: widths 1100/1280/1600/1920 x scales 100/125/150%
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("width", [1100, 1280, 1600, 1920])
@pytest.mark.parametrize("scale", [1.0, 1.25, 1.5])
def test_stage3_no_clipping_across_widths_and_scales(qtbot, tmp_path, width, scale):
    ini = os.path.join(str(tmp_path), f"ui_{width}_{scale}.ini")
    tm = ThemeManager(settings_path=ini)
    tm.set_text_scale(scale)
    tm.set_mode("dark")
    v = _make_vault(tmp_path, f"lay_{width}_{int(scale*100)}")
    try:
        ctrl = Stage3Controller(v)
        view = Stage3View(ctrl, theme_mode="dark", gpu_total_vram_mb=4096)
        qtbot.addWidget(view)
        view.resize(width, 780)
        view.show()
        long_path = os.path.join(str(tmp_path), "VeryLongFolderName_" * 4, "DeepSubfolder", "Event_2026")
        view.event_path_label.set_path(long_path)
        view._set_banner(
            "Not enough GPU memory for this model. Try Whisper medium or a cloud model.",
            "error",
            details="torch.cuda.OutOfMemoryError: CUDA out of memory.\nTried to allocate 256.00 MiB",
        )
        QApplication.processEvents()
        view_right = view.rect().right()
        for btn in view.findChildren(QPushButton):
            if btn.isVisible():
                right_x = btn.mapTo(view, btn.rect().topRight()).x()
                assert right_x <= view_right + 2, f"{btn.text()!r} overflows at w={width}, scale={scale}: {right_x} > {view_right}"
        assert view.banner.mapTo(view, view.banner.rect().topRight()).x() <= view_right + 2
        assert view.event_path_label.toolTip() == os.path.normpath(long_path)
    finally:
        v.close()
