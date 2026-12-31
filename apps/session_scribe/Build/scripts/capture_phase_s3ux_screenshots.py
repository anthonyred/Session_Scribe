"""
scripts/capture_phase_s3ux_screenshots.py

Captures offscreen light & dark screenshots for Phase S3UX into
Docs\\ui_migration\\qs3ux_screenshots\\ using synthetic data only.
Never touches the real vault, D:\\Events, or real %LOCALAPPDATA%\\SessionScribe.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

_BUILD_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BUILD_ROOT not in sys.path:
    sys.path.insert(0, _BUILD_ROOT)

_TMP = tempfile.mkdtemp(prefix="ss_s3ux_shots_")
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
os.environ["SESSION_SCRIBE_DATA_DIR"] = _TMP

from PySide6.QtWidgets import QApplication

from gui_qt.controllers.event_context import EventContext
from gui_qt.controllers.providers_controller import ProvidersController
from gui_qt.controllers.stage3_controller import ClipRow, LoadedEvent, Stage3Controller, compute_totals
from gui_qt.theme.manager import ThemeManager
from gui_qt.views.main_window import MainWindow
from gui_qt.views.model_chooser import ModelChooserWidget
from gui_qt.views.stage3_view import Stage3View
from scribe_core.stt_providers import AvailabilityResult, AvailabilityStatus, ProviderKeyStore, STTProviderRegistry
from scribe_core.voice_vault import VoiceVault

OUT_DIR = os.path.normpath(os.path.join(_BUILD_ROOT, "..", "Docs", "ui_migration", "qs3ux_screenshots"))


def _save(widget, name: str) -> None:
    QApplication.processEvents()
    QApplication.processEvents()
    pm = widget.grab()
    path = os.path.join(OUT_DIR, name)
    pm.save(path, "PNG")
    print(f"Saved {path}")


def _make_sample_rows():
    return [
        ClipRow(1, "VID_001", "VID_001.mp4", r"C:\Synthetic\Event\VID_001.mp4", 1, "Speaker A", 1, 251.0, "Done", 100.0, "Done", "local", 42.0, None, True),
        ClipRow(2, "VID_002", "VID_002.mp4", r"C:\Synthetic\Event\VID_002.mp4", 1, "Speaker A", 1, 310.0, "Running", 48.0, "Transcribing", "local"),
        ClipRow(3, "VID_003", "VID_003.mp4", r"C:\Synthetic\Event\VID_003.mp4", 2, "Panel B", 3, 543.0, "Pending", 0.0, "Pending", "cloud"),
        ClipRow(4, "VID_004", "VID_004.mp4", r"C:\Synthetic\Event\VID_004.mp4", 2, "Panel B", 3, 198.0, "Failed", 0.0, "Failed", "local", error_message="Not enough GPU memory"),
    ]


def main() -> int:
    os.makedirs(OUT_DIR, exist_ok=True)
    app = QApplication([])
    from scribe_core.wordlist import generate_memorable_passphrase

    vdir = os.path.join(_TMP, "vault")
    vault = VoiceVault(keys_dir=vdir, time_cost=1, memory_cost=1024, parallelism=2)
    ok, msg = vault.initialize(generate_memorable_passphrase(6))
    assert ok, msg

    cache_dir = os.path.join(_TMP, "wcache")
    os.makedirs(cache_dir, exist_ok=True)
    for fn in ("medium.pt", "large-v3-turbo.pt"):
        with open(os.path.join(cache_dir, fn), "wb") as fh:
            fh.write(b"x")

    ks = ProviderKeyStore(providers_dir=os.path.join(_TMP, "prov"), project_root=_TMP)
    ks.set_provider_allowed("groq", True)
    ks.set_api_key("groq", "gsk_FAKEKEY00000000001234")
    reg = STTProviderRegistry(keystore=ks)
    pctrl = ProvidersController(registry=reg)
    amap = {
        "groq:whisper-large-v3-turbo": AvailabilityResult("groq", "whisper-large-v3-turbo", AvailabilityStatus.AVAILABLE, reason="Ready", latency_ms=118.0),
        "openai:whisper-1": AvailabilityResult("openai", "whisper-1", AvailabilityStatus.NEEDS_API_KEY, reason="Add key in Stage 1 → APIs"),
        "deepgram:nova-3": AvailabilityResult("deepgram", "nova-3", AvailabilityStatus.CONSENT_REQUIRED, reason="Audio sharing is OFF"),
    }

    try:
        for mode in ("light", "dark"):
            tm = ThemeManager(settings_path=os.path.join(_TMP, f"ui_{mode}.ini"))
            tm.set_mode(mode)
            tm.apply(app)

            ctx = EventContext()
            ev_path = r"D:\Synthetic_Events\VeryLongConferenceName_2026_Annual_Summit\Session_Folder"
            ctx.set_current_event(ev_path, event_name="Annual Summit 2026", source="stage2")

            # Stage 1 tabs
            win = MainWindow(theme_manager=tm, vault=vault, open_providers=True, event_context=ctx)
            win.resize(1280, 780)
            win.show()
            _save(win, f"stage1_tabs_{mode}.png")
            win.close()

            # Stage 3 views
            ctrl = Stage3Controller(vault)
            view = Stage3View(ctrl, theme_mode=mode, event_context=ctx, gpu_total_vram_mb=4096, cache_dir=cache_dir)
            view.providers_ctrl = pctrl
            view.model_chooser.providers_ctrl = pctrl
            view.model_chooser.refresh_local_models()
            view.model_chooser.refresh_cloud_models(availability_map=amap)
            view.resize(1280, 820)
            view.show()

            # Idle
            view.event_name_label.setText("No event loaded")
            view.event_path_label.set_path("")
            _save(view, f"stage3_idle_{mode}.png")

            # Loaded
            rows = _make_sample_rows()
            view.event_name_label.setText("Annual Summit 2026")
            view.event_path_label.set_path(ev_path)
            view.model.set_rows(rows)
            view.empty_state.hide()
            view.table.show()
            view._update_totals(compute_totals(rows))
            view._set_banner("Loaded 4 clip(s) from Annual Summit 2026.", "success")
            _save(view, f"stage3_loaded_{mode}.png")

            # Running
            view.status_line_label.setText("Clip 2 of 4  ·  Transcribing")
            view.progress_bar.set_progress(48, "VID_002.mp4", animate=False)
            view.eta_label.setText("ETA: 00:02:14")
            view.gpu_label.setText("VRAM: 2915 / 4096 MB")
            view.elapsed_label.setText("Elapsed: 00:01:58")
            view._last_snap_logs = [
                "[18:01:02] Started transcribing selected clips: 4 clip(s) | engine=local | model=whisper-medium | lang=en",
                "[18:01:09] Loaded Whisper model 'medium' on cuda.",
                "[18:01:44] Completed VID_001.mp4 (251.0s audio in 42.0s).",
            ]
            view._last_snap_warnings = [
                "[18:01:10] UserWarning: 1Torch was not compiled with flash attention.",
                "[18:01:18] UserWarning: Failed to launch Triton kernels; falling back to a slower DTW implementation...",
            ]
            view._refresh_log_view()
            view._set_run_buttons_enabled(running=True)
            _save(view, f"stage3_running_{mode}.png")

            # Failed with friendly message & expanded Details
            view._set_run_buttons_enabled(running=False)
            view.status_line_label.setText("Failed")
            view.gpu_label.setText("GPU/VRAM: Idle")
            view._set_banner(
                "Not enough GPU memory for this model. Try Whisper medium or a cloud model.",
                "error",
                details="Traceback (most recent call last):\n  File \"transcribe_worker.py\", line 743, in main\n    res_local = local_model.transcribe(chunk_wav, **transcribe_kwargs)\ntorch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 256.00 MiB.",
            )
            view.btn_details.setChecked(True)
            view.btn_use_turbo_fallback.show()
            _save(view, f"stage3_failed_expanded_{mode}.png")

            # Warnings shown
            view.btn_details.setChecked(False)
            view.show_warnings_cb.setChecked(True)
            view._refresh_log_view()
            _save(view, f"stage3_warnings_shown_{mode}.png")

            # Standalone Model Chooser Local (wrapped in Card for clean background)
            from gui_qt.views.components import Card
            mc_wrap = Card(padding=16)
            mc = ModelChooserWidget(
                providers_ctrl=pctrl,
                event_context=ctx,
                gpu_total_vram_mb=4096,
                cache_dir=cache_dir,
            )
            mc_wrap.body_layout.addWidget(mc)
            mc_wrap.resize(820, 190)
            mc_wrap.show()
            mc.set_mode("local")
            mc.select_model("whisper-large-v3-turbo")
            _save(mc_wrap, f"model_chooser_local_{mode}.png")

            # Cloud mode
            mc.refresh_cloud_models(availability_map=amap)
            mc.set_mode("cloud")
            mc.set_selected_duration(600.0)
            mc.set_last_checked("18:05:12")
            _save(mc_wrap, f"model_chooser_cloud_{mode}.png")

            mc_wrap.close()
            view.close()
    finally:
        vault.close()
        shutil.rmtree(_TMP, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
