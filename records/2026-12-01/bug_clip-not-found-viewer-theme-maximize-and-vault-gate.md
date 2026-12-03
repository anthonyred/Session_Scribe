# Bug & Feature Record: Clip Path Resolution, Viewer Dark Mode, Dialog Maximize, and Mandatory Vault Gate for Transcription

- **Date:** 2026-12-01
- **What was asked / symptoms:**
  1. **"Clip not found" error (1 or 2 clips):** Transcription failed saying a clip file was missing after Stage 2 separated files into `data\Videos\`. Also explain why `VID20261128162112.txt` showed `Transcription Duration: 00:00:03`.
  2. **Transcript Viewer/Editor dark mode:** Text area remained white with dark text while the rest of the window was dark, and the top info bar truncated `Location:` with `...`.
  3. **Missing Maximize button:** Transcript Viewer/Editor, NVIDIA Hosted Speech Models, Cloud Test Transcription, Domain Glossary, and Rename Existing Transcripts dialogs lacked the native Maximize button on Windows.
  4. **Passphrase required before transcription:** Enforce an unlocked Voice Vault before launching any transcription (Stage 3 test/full/re-transcribe/cloud-test/batch) while keeping Stage 2 offline setup and Stage 3 viewing/Approve/Combine available while locked.

---

## Root Cause Analysis (A & C)

### A. "Clip not found" and Stale Paths
- **Exact error messages found:**
  - `scribe_core/event_paths.py`: `"Clip file is missing: {path}"` (raised in `validate_clips_for_event`, displayed by `gui/stage3_tab.py` `_start_transcription_job` in `"Stage 3 stopped"` modal).
  - `gui/roster_dialog.py`: `"Clip file not found: {target_path}"`.
  - `scribe_core/run_comparison.py`: `"Media file not found for clip '{clip_name}' in '{event_root}'"`.
  - `scribe_core/clip_probe.py`: `"Video file not found: {video_path}"`.
- **Log inspection:** `C:\Users\antho\AppData\Local\SessionScribe\logs\session_scribe.log` contained only Voice Vault lock/unlock/throttle `INFO`/`WARNING` entries and zero tracebacks (Stage 3 validation errors appear in UI modals/event logs rather than `session_scribe.log`).
- **Real-event forensic evidence (`D:\Events\25.Lakehouse` & `D:\Events\24.INOUG`):**
  - `move_log.json` moved clips from `data\` to `data\Videos\`, yet `manifest.json` saved afterward still held `path` pointing at `data\<clip>.mp4` because `Stage2Tab._confirm_separation` and `_undo_separation` did not refresh in-memory paths or synchronize an existing manifest, and `_save_manifest` / `_save_manifest_quiet` serialized stale paths.
  - Stage 3 `validate_clips_for_event` checked `os.path.isfile(path)` directly with no `data\Videos\` fallback inside `event_root`, blocking `Stage3Tab._start_transcription_job` before launching `transcribe_worker.py`.
  - Secondary bugs found: `gui/stage3_tab.py` read top-level `manifest_data.get("event_id", "")` while `ManifestManager.build_manifest` stores `event_id` inside `manifest["event"]["event_id"]`; `Stage2Tab._run_session_detection` checked `os.path.isdir(videos_dir)` exclusively without scanning fallback `data\`; and `Stage3Tab._run_test_transcription` raised `ValueError` when a `run_X_Y` child row was selected.
- **`VID20261128162112.txt` finding:** Separate normal behavior, not a failure. `run_comparison.py` writes `Transcription Duration: 00:00:03` for elapsed model wall-clock processing time (`3.70s` for an `86.04s` clip at `23.25x` real-time using NVIDIA Parakeet TDT 0.6B v2). The file is complete (`41` lines covering `[16:21:14.560]`–`[16:22:37.680]`); headers occupy the first ~14 lines, leaving ~2 visible dialogue lines above the initial scroll fold in a standard window.

### C. Missing Maximize Button on Toplevels
- Calling `win.transient(parent)` on Windows strips `WS_MAXIMIZEBOX` and `WS_MINIMIZEBOX` from Win32 `GWL_STYLE`. Restoring `WS_MAXIMIZEBOX | WS_THICKFRAME` + enabling `SC_MAXIMIZE` via `SetWindowLongW` / `SetWindowPos` / `<Map>` restores Maximize/Restore without calling unsafe minimize on transient dialogs (`TclError: can't iconify ... it is a transient`).

---

## What was Changed / Fix

1. **Canonical In-Event Clip Path Resolution & Stage 2/3 Sync (`scribe_core/event_paths.py`, `scribe_core/transcribe_worker.py`, `gui/stage2_tab.py`, `gui/roster_dialog.py`, `gui/stage3_tab.py`):**
   - Added `get_manifest_event_id`, `resolve_media_path_in_event`, and `resolve_clip_media_path`, and updated `validate_clips_for_event` and `_clip_disk_status` to resolve files within `<event_root>` (`recorded path` -> `data\Videos\` -> `Videos\` -> `data\` -> root) while still flagging deleted/truly missing files.
   - Synced paths on separation, undo, and manifest save in `gui/stage2_tab.py`; scanned both `data\Videos\` and `data\` during session detection; fixed worker, `RosterDialog`, nested `event_id`, and child-row selection in `_run_test_transcription`.
   - Fixed `_on_vault_state_changed` in `gui/stage3_tab.py` to schedule UI refresh safely via `after_idle(..., silent=True)` so background vault auto-lock never mutates Tk widgets off-thread or fires modal warnings mid-edit.

2. **Transcript Viewer/Editor Dark Mode & Header Wrapping (`gui/theme.py`, `gui/stage3_tab.py`):**
   - Added theme tokens (`editor_bg`, `editor_readonly_bg`, `editor_fg`, `editor_cursor`, `editor_sel_bg`, `editor_sel_fg`, `find_match_bg/fg`, `find_active_bg/fg`, `editor_header_fg`, `editor_speaker_fg`, `editor_timestamp_fg`) to Light, Graphite, and Midnight palettes and verified WCAG AA contrast in `THEME_COLOR_PAIRS`.
   - Updated `style_code_panel` (supporting Read vs Edit surfaces and `ttk.Scrollbar`), added `register_theme_dialog` with `<Destroy>` cleanup and `get_effective_theme()`, and scoped `_create_tab_images` / `_LAST_APPLIED_STATE` to each Tk interpreter so live switching updates open dialogs cleanly.
   - Replaced `ScrolledText` in `TranscriptEditorDialog` with `tk.Text` + `ttk.Scrollbar`, applied structural tags (`header_line`, `timestamp_tag`, `speaker_tag`), find highlight tags, wrapped header label with dynamic `wraplength` + `ToolTip`, and semantic status colors.

3. **Shared Maximize Helper & Large Dialog Layouts (`gui/theme.py`, `gui/stage3_tab.py`):**
   - Added `enable_window_buttons(win, maximize=True, minimize=False)` and applied it to `TranscriptEditorDialog`, Cloud Test Transcription, NVIDIA Hosted Speech Models, Domain Glossary, Rename Existing Transcripts, and `ReTranscribeDialog`.

4. **Mandatory Vault Unlock Gate for Transcription (`scribe_core/voice_vault.py`, `scribe_core/transcription_manager.py`, `scribe_core/run_comparison.py`, `scribe_core/cloud_engine.py`, `gui/vault_dialog.py`, `gui/stage3_tab.py`):**
   - Added `VaultLockedError` and `require_unlocked_vault`; enforced at `TranscriptionManager` (`prepare_job_config` & `run_worker_blocking`), `execute_clip_retranscription`, and `run_test_transcription` whenever `vault` is passed.
   - Added `VaultRequiredForTranscriptionDialog` (with `Set up Vault` button) and `ensure_vault_unlocked_for_transcription` + `Stage3Tab._ensure_vault_unlocked_for_transcription`; wired all Stage 3 transcription launch paths (`_start_transcription_job`, `_run_test_transcription`, `_run_full_transcription`, `_test_transcription_clicked`, `_open_retranscribe_dialog`, `ReTranscribeDialog._on_start_clicked`, `_execute_retranscription`) with non-error cancellation feedback and `begin_run()`/`end_run()` suppression.

---

## Files Touched

- `scribe_core/event_paths.py`, `scribe_core/transcribe_worker.py`, `scribe_core/voice_vault.py`, `scribe_core/transcription_manager.py`, `scribe_core/run_comparison.py`, `scribe_core/cloud_engine.py`
- `gui/theme.py`, `gui/stage2_tab.py`, `gui/roster_dialog.py`, `gui/vault_dialog.py`, `gui/stage3_tab.py`
- `tests/test_clip_resolution_viewer_maximize_vault_gate.py`, `tests/test_model_registry_and_compare.py`
- `docs/images/viewer_dark_restored.png`, `docs/images/viewer_dark_maximised.png`, `docs/images/viewer_light_restored.png`, `docs/images/viewer_light_maximised.png`
- `README.md`, `CHANGELOG.md`, `records/2026-12-01/*`, `records/registers/*`

## How it was Verified

- Ran `.venv\Scripts\python.exe -m pytest tests\test_clip_resolution_viewer_maximize_vault_gate.py -p no:faulthandler -v` (8 synthetic tests covering 1-clip & 2-clip separation/sync, missing clip detection, dark/light viewer live switch, Maximize/zoom across all 5 dialogs, and locked/uninitialized/cancelled/unlocked vault gates + offline Stage 2/Approve/Combine) — **8 passed**.
- Ran `.venv\Scripts\python.exe -m pytest tests --ignore=tests\test_stage2_acceptance.py -p no:faulthandler -q` (`test_stage2_acceptance.py` requires external `D:\Events\17.ElevateUai_cybersecurity` media) — **367 passed, 20 skipped, 12 subtests passed** in 192.03s.
- Visual screenshot verification of `TranscriptEditorDialog` in `docs/images/` (`viewer_dark_restored.png`, `viewer_dark_maximised.png`, `viewer_light_restored.png`, `viewer_light_maximised.png`) using synthetic data only.
