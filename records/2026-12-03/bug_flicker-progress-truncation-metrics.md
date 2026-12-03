# Bug & Build Record: Flicker-Free Subprocesses, Async Progress Bars, Dialog Truncation Audit & Plain-Word Inspect Metrics

- **Date:** 2026-12-03
- **Type:** `bug`
- **Status:** Fixed and verified (synthetic tests only)

---

## 1. What Was Asked / Symptom

1. **Flickering windows during Enrollment `Inspect Sample` and Stage 3 transcription** (under `pythonw.exe`).
2. **Missing progress UI & frozen controls:**
   - Enrollment `Inspect Sample` needed a permanently reserved progress bar + stage label (`Extracting audio` → `Checking quality` → `Detecting speakers` → `Creating voiceprint` → `Done`), disabled action buttons while running, working Cancel, theme tokens, and zero layout jump.
   - Stage 3 transcription needed the same reserved progress area showing per-clip and per-chunk progress with elapsed time, queue-polled off-UI execution, disabled action buttons while running, and immediate Cancel response.
3. **Clipped / truncated text in Enrollment and other dialogs** across 100%–175% DPI scaling (e.g., consent checkbutton, time range hint, `Override & Stage (Borderline)` button).
4. **Show the numbers after Inspect:** Plain-word display of speech seconds, SNR (dB), overlap seconds, secondary-speaker seconds, and why the sample is Pass / Borderline / Fail, without altering any quality threshold.

---

## 2. Root Causes (with Diagnostic Evidence)

1. **Subprocess console flicker + UI blocking + dynamic pack/unpack (`scratch/diag_before.json`):**
   - Running `scratch/diag_window_flicker.py` under `.venv\Scripts\pythonw.exe` before fixes measured **9 of 9** subprocess calls (`ffmpeg`, `ffprobe.EXE`, `nvidia-smi`, `ffmpeg.EXE`, `pythonw.exe`) running with `creationflags=0x0`, `has_CREATE_NO_WINDOW=False`, and `has_hidden_startupinfo=False`. On Windows without a console attached to `pythonw.exe`, spawning CUI binaries without `CREATE_NO_WINDOW` causes flashing console/terminal windows.
   - Enrollment `_on_inspect_sample()` ran FFmpeg + quality + diarization + embedding synchronously on the Tk main thread, producing UI heartbeat lags of **`801.4 ms` and `191.2 ms`** (`inspect_block_or_total=256.1 ms` even with mocked neural models).
   - Stage 3 `_start_transcription_job()` ran network preflight checks (`hf_preflight.run_hf_preflight_check`, `_cloud_engine.run_cloud_preflight_check`) synchronously on the UI thread, and `_worker_thread` pushed callbacks via raw `self.after(0, ...)` from a background thread without a `queue.Queue`.
   - `VoiceProfileEnrollmentDialog` packed and unpacked `quality_lbl`/`dup_banner` dynamically without reserved containers (`quality_lbl mapped before=0 after=1`), while `ReTranscribeDialog` dynamically packed/unpacked `progress_frame`.
2. **Dialog & text truncation (`scratch/diag_truncation.py`):**
   - `theme.center_dialog()` forced `w = width`, `h = height` even when scaled fonts caused `dialog.winfo_reqwidth()` / `winfo_reqheight()` to exceed explicit baseline widths, squeezing buttons (`'Change now'`, `'Close'`, `'Next: Setup 2FA (TOTP) ➔'`, `'Change Role'`, `'▶ Play Sample'`, `'■ Stop'`) below `winfo_reqwidth()`.
   - Long labels (`Notice:` in `DestructiveConfirmationDialog`, `Strength:` in `InitializeVaultDialog`, header in `VaultRequiredForTranscriptionDialog`, consent line and hint in `VoiceProfileEnrollmentDialog`) lacked dynamic wrapping (`wraplength` + `<Configure>`), while radio/button toolbars in `SessionConfigDialog`, `EventRosterDialog`, `RosterDialog`, and `VoiceProfileEnrollmentDialog` overcrowded single horizontal rows at 150%–175% scaling. `Glossary` and `Rename` dialogs in `stage3_tab.py` also called `center_dialog()` before widgets were packed.
   - Bonus catch: `Stage2Tab._sync_loaded_media_paths()` (`gui/stage2_tab.py:1399`) passed `paths["scribe"]` (a directory) instead of `manifest_path` to `ManifestManager.load_manifest()`, raising `PermissionError` swallowed by `except Exception`.

---

## 3. What Was Changed

- **Shared hidden subprocess helper (`scribe_core/subprocess_utils.py`):**
  - Added `hidden_subprocess_kwargs()`, `run_hidden()`, `popen_hidden()`, and `install_hidden_subprocess_defaults()` setting `CREATE_NO_WINDOW` (`0x08000000`) + `STARTF_USESHOWWINDOW` + `SW_HIDE`.
  - Replaced every child-process call site across the app and scripts:
    - `scribe_core/audio_extractor.py` (`popen_hidden`, `run_hidden`, plus `cancel_event` polling for immediate Cancel)
    - `scribe_core/clip_probe.py` (2 `run_hidden` sites)
    - `scribe_core/cloud_engine.py` (2 `run_hidden` sites)
    - `scribe_core/multi_speaker.py` (`run_hidden`)
    - `scribe_core/transcribe_worker.py` (3 `run_hidden` sites + `install_hidden_subprocess_defaults()`)
    - `scribe_core/transcription_manager.py` (`popen_hidden`)
    - `scribe_core/usage_ledger.py` (`nvidia-smi` via `run_hidden`)
    - `scribe_core/voice_library.py` (`run_hidden`)
    - `gui/app.py` (`install_hidden_subprocess_defaults()` in `SessionScribeApp.__init__` and `launch_gui()`)
    - `scripts/audit_u0_metadata.py`, `scripts/check_key_match.py`, `scripts/preflight_check.py`, `scripts/test_cloud_harness.py`, `scripts/verify_step3.py` (`run_hidden`)
- **Async Enrollment Inspect, progress bar, plain-word metrics & wrapping (`gui/enrollment_dialog.py`, `scribe_core/enrollment_manager.py`, `scribe_core/voice_quality_checker.py`):**
  - Added `progress_callback` and `cancel_event` to `EnrollmentManager.inspect_sample()` and `evaluate_sample_quality()` without changing any threshold (`MIN_SPEECH_DURATION_SECONDS=10.0`, `MIN_SNR_DB=12.0`, `BORDERLINE_*`).
  - Converted `Inspect Sample` and `Commit` to background threads sending updates via `queue.Queue` polled with `after(40, ...)`.
  - Permanently reserved `inspect_progress_frame` (`inspect_stage_lbl`, `inspect_pbar`, `inspect_pct_lbl`, `btn_cancel_inspect`), `dup_slot`, and `quality_slot` with `pack_propagate(False)` to eliminate layout jumping.
  - Added `compute_secondary_speaker_seconds()` and `format_quality_metrics_report()` showing Speech (s), SNR (dB), Overlap (s), Secondary speaker (s), and plain-word Pass/Borderline/Fail explanation.
  - Re-built consent checkbutton with wrapping `lbl_consent`, separate `lbl_range_hint`, 2-row action buttons (`btn_accept_borderline` `'Override & Stage (Borderline)'`), and larger baseline geometry (`820x780`, min `760x640`).
- **Stage 3 progress, chunk telemetry & queue polling (`gui/stage3_tab.py`, `scribe_core/transcribe_worker.py`):**
  - Added chunk/substage `{"type": "progress", ...}` events in `transcribe_worker.py` (`Probing audio`, `Extracting audio`, `Transcribing`, `Detecting speakers`, `Creating voiceprints`).
  - Permanently reserved Section 3 `progress_panel` containing `stage3_stage_lbl`, `stage3_elapsed_lbl`, `speed_lbl`, `prog_bar` + `clip_pct_lbl`, and `chunk_prog_bar` + `chunk_pct_lbl` (switching cleanly between `determinate` and `indeterminate`).
  - Offloaded HF/Cloud preflight checks and worker events onto `_worker_queue` (`queue.Queue`) polled via `after(40, _poll_worker_queue)`, disabled conflicting action buttons while running, and kept `btn_cancel` responsive.
  - Reserved `ReTranscribeDialog.progress_frame` in-place with `queue.Queue` polling.
- **App-wide dialog truncation & Stage 2 manifest sync fix (`gui/theme.py`, `gui/vault_dialog.py`, `gui/event_roster_dialog.py`, `gui/session_config_dialog.py`, `gui/roster_dialog.py`, `gui/reidentify_dialog.py`, `gui/stage3_tab.py`, `gui/stage2_tab.py`):**
  - Updated `theme.center_dialog()` to use `max(width or 0, dialog.winfo_reqwidth())` and `max(height or 0, dialog.winfo_reqheight())` clamped to work area.
  - Fixed wrapping/layout across `TextSizeDialog`, `InitializeVaultDialog`, `PassphraseAgeWarningDialog`, `DestructiveConfirmationDialog`, `QuarantineManagerDialog`, `VaultRequiredForTranscriptionDialog`, `EventRosterDialog`, `SessionConfigDialog`, `RosterDialog`, `ReidentifyDialog`, `GlossaryDialog`, and `RenameTranscriptsDialog`.
  - Fixed `ManifestManager.load_manifest(manifest_path)` in `gui/stage2_tab.py:1399`.

---

## 4. Files Touched

- `scribe_core/subprocess_utils.py` (new)
- `scribe_core/audio_extractor.py`, `scribe_core/clip_probe.py`, `scribe_core/cloud_engine.py`, `scribe_core/enrollment_manager.py`, `scribe_core/multi_speaker.py`, `scribe_core/transcribe_worker.py`, `scribe_core/transcription_manager.py`, `scribe_core/usage_ledger.py`, `scribe_core/voice_library.py`, `scribe_core/voice_quality_checker.py`
- `gui/app.py`, `gui/enrollment_dialog.py`, `gui/stage3_tab.py`, `gui/stage2_tab.py`, `gui/theme.py`, `gui/vault_dialog.py`, `gui/event_roster_dialog.py`, `gui/session_config_dialog.py`, `gui/roster_dialog.py`, `gui/reidentify_dialog.py`
- `scripts/audit_u0_metadata.py`, `scripts/check_key_match.py`, `scripts/preflight_check.py`, `scripts/test_cloud_harness.py`, `scripts/verify_step3.py`
- `tests/test_ui_progress_and_subprocess.py` (new), `tests/test_dialog_geometry_and_scaling.py`
- `README.md`, `CHANGELOG.md`, `records/2026-12-03/INDEX.md`, `records/2026-12-03/bug_flicker-progress-truncation-metrics.md`, `records/registers/BUGS.md`, `records/registers/README.md`

---

## 5. How It Was Verified

1. **Before vs After `pythonw.exe` diagnostic (`scratch/diag_window_flicker.py` → `scratch/diag_before.json` / `scratch/diag_after.json`):**
   - **Before:** 9/9 subprocesses had `creationflags=0x0`, `has_CREATE_NO_WINDOW=false`, `has_hidden_startupinfo=false`; synchronous Inspect caused UI heartbeat lags of `801.4 ms`, `191.2 ms`; `Enroll quality_lbl` jumped from unmapped (`0`) to mapped (`1`).
   - **After:** 8/8 subprocesses (`ffmpeg`, `ffprobe.EXE`, `nvidia-smi`, `ffmpeg.EXE`, `pythonw.exe`) had `creationflags=0x8000000`, `has_CREATE_NO_WINDOW=true`, `has_hidden_startupinfo=true`; 0 unexpected console/terminal windows appeared (`EnumWindows` saw only the 2 Tk windows); `btn_commit rooty delta=0px`; `Stage3 log_text rooty delta=0px`.
2. **Truncation diagnostic (`scratch/diag_truncation.py`):**
   - **Before:** 206 findings across 20 dialogs (`100%`–`175%`), including `reqwidth > width` / right-edge clipping in 13 dialogs.
   - **After:** 0 horizontal / `reqwidth` / right-edge truncations across all 20 dialogs at all 4 scales (`100%`, `125%`, `150%`, `175%`).
3. **Automated tests (all synthetic data, never touched real vault or `D:\Events`):**
   - Targeted suite (`test_ui_progress_and_subprocess.py`, `test_dialog_geometry_and_scaling.py`, `test_vault_v4_enrollment.py`, `test_clip_resolution_viewer_maximize_vault_gate.py`, `test_stage3_live_timers.py`): all non-slow tests passed (`0` failures).
   - Full fast suite (`tests/` excluding `test_stage2_acceptance.py`, fast mode): **369 passed, 25 skipped, 0 failed** (plus direct pass of all Tk scaling & progress tests).

---

## 6. How to Roll It Back

Revert the touched source/test files via `git checkout -- <file>` and remove `scribe_core/subprocess_utils.py` and `tests/test_ui_progress_and_subprocess.py`.
