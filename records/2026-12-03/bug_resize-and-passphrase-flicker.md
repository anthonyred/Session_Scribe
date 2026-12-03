# Bug Record: Window Maximize/Resize Flicker & Passphrase Entry/KDF UI Blocking

- **Date:** 2026-12-03
- **Type:** `bug`
- **Status:** Fixed and verified (synthetic data only)

---

## 1. What Was Asked / Symptom

Screen flickering when maximizing/restoring or resizing the main window across tabs, and while typing or submitting passphrases in the Voice Vault **Unlock**, **Setup (`InitializeVaultDialog`)**, and **Change Passphrase** dialogs.

---

## 2. Root Causes (with Measured BEFORE Evidence)

Measured with temporary runtime instrumentation across main window tabs, Unlock/Setup/Change Passphrase flows, Transcript Viewer, and Stage 2/3 dialogs (synthetic data, real Argon2id defaults for Vault dialogs):

1. **Synchronous Argon2id KDF & hidden crash in Vault submit handlers (`gui/vault_dialog.py`):**
   - `UnlockVaultDialog._on_unlock` dynamically packed `status_lbl` (`widgets_destroyed=11`), called `self.update_idletasks()` (`1`), and ran `self.vault.unlock(pwd)` synchronously on the UI thread (`kdf_calls_on_ui=1`, **`max_ui_block_ms=709.56 ms`**, wall `1147.15 ms`).
   - `InitializeVaultDialog._on_finalize` (`line 955`) and `ChangePassphraseDialog._on_submit` (`line 673`) both passed `foreground="#555555"` to `_set_error2`/`_set_status` whose parameter was named `fg`, raising `TypeError: ... got an unexpected keyword argument 'foreground'` (and below that also called `vault.initialize` / `vault.change_passphrase` synchronously with `update_idletasks()`).
2. **Synchronous `zxcvbn` keystroke evaluation (`gui/vault_dialog.py`):**
   - Typing 25 characters into Setup (`_on_pass_change`) or Change Passphrase (`_on_new_pass_change`) ran `evaluate_passphrase_strength(pwd)` synchronously on the UI thread on **every keystroke** (`strength_calls_on_ui=25` each), mutating `strength_lbl` synchronously.
3. **ScrollableTab scrollregion & canvas width ping-pong (`gui/scrollable_tab.py`):**
   - `_on_canvas_configure` (`line 450`) and `_on_inner_configure` (`line 442`) unguardedly reset `scrollregion` (`4` updates on single max+restore, `12` across 6 Stage 3 drag steps) and re-configured inner canvas width without checking cached dimensions, producing `106` `<Configure>` events (Stage 2 max+restore) and `354` (Stage 3 drag).
4. **Stage 3 Treeview column thrashing (`gui/stage3_tab.py`):**
   - `_on_table_configure` (`line 4115`) used a 35 ms debounce, did not filter height-only resizes, and `_recompute_column_widths` unconditionally rewrote all 20 `clip_tree`/`totals_tree` `.column()` definitions (`40` calls on 1 max+restore; **`120`** across 6 drag steps).
5. **Resize disk writes & un-debounced dialog `<Configure>`/`<Map>` handlers (`gui/app.py`, `gui/theme.py`, `gui/stage3_tab.py`, dialogs):**
   - `SessionScribeApp._handle_window_resize_or_move` (`gui/app.py:348`) ran synchronous `ui_settings.save_ui_settings` (`2` times on max+restore, `6` times in 6 drag steps), including while zoomed.
   - `theme.enable_window_buttons` bound `<Map>` without checking `event.widget is win`, firing Win32 frame updates on child widgets; `set_window_dark_title_bar` invoked `DwmSetWindowAttribute` without caching `(hwnd, dark)` state or deferring unmapped windows.
   - Dialog `<Configure>` handlers (`Unlock`, `Setup`, `PassphraseAgeWarning`, `DestructiveConfirmation`, `VaultRequiredForTranscription`, `TranscriptEditor`, `EventRoster`, `SessionConfig`, `Roster`, `Reidentify`, `ReTranscribe`, `TextSize`, `CloudTest`, `NvidiaModels`, `Glossary`, `PlaceholderNames`, `About`) rewrote `wraplength` (`16` times in Unlock resize, `24` in Setup resize, `12` in Reidentify resize, `8` in Transcript Viewer) and `canvas.bbox("all")` un-debounced on every event (`ReTranscribeDialog`: `210` `<Configure>` events in 3 steps; `RosterDialog` had two competing handlers resizing `canvas` width).

---

## 3. What Was Changed

- **`gui/vault_dialog.py`:**
  - Added `_AsyncStrengthEvaluator` (140 ms keystroke debounce + background worker thread + `queue.Queue` polled via `after(30, ...)` with stale-sequence discard and in-place label updates only on text/color change).
  - Converted `UnlockVaultDialog._on_unlock`, `InitializeVaultDialog._on_finalize` (and `_on_next_to_step2`), and `ChangePassphraseDialog._on_submit` to daemon worker threads + `queue.Queue` + `after(35, ...)` polling with visible busy states (`"Unlocking…"`, `"Creating vault…"`, `"Updating passphrase…"`), disabled inputs during KDF, zero `update_idletasks()` calls, and fixed `_set_status`/`_set_error2` to accept both `fg` and `foreground`.
  - Reserved fixed-height `pack_propagate(False)` status/error slots (`status_slot`, `error1_slot`, `error2_slot`) so status/error messages cause `0px` layout jump while keeping hidden labels unmapped when empty.
- **`gui/theme.py`:**
  - Cached `(hwnd, dark)` in `set_window_dark_title_bar` and deferred unmapped windows to a single one-shot `<Map>` (`_ss_dwm_map_done`); guarded `<Map>` in `enable_window_buttons` with `event.widget is w` and `_ss_win_btns_state`.
  - Added `bind_debounced_width_configure(win, on_width_change, delay_ms=45)` (width-only > 3px filter + coalesce) and width-change caching in `MessageBar._on_configure` and `TextSizeDialog`.
- **`gui/scrollable_tab.py`:**
  - Coalesced `_on_inner_configure` via `after(16, _apply_scrollregion)` and cached `_last_canvas_w`, `_last_canvas_h`, and `_last_scrollregion` so identical bboxes/widths are skipped.
- **`gui/app.py` & `gui/ui_settings.py`:**
  - Debounced `_on_window_configure` to 300 ms, skipped overwriting `window_width`/`window_height`/`window_x`/`window_y` while `state() == "zoomed"`, persisted `window_maximized` in `ui.ini` / `ui_settings.json` (restoring both maximized state and last normal geometry on next launch), and skipped redundant `save_ui_settings` writes when unchanged.
- **`gui/stage2_tab.py`, `gui/stage3_tab.py`, `gui/event_roster_dialog.py`, `gui/session_config_dialog.py`, `gui/roster_dialog.py`, `gui/reidentify_dialog.py`:**
  - Increased `_on_table_configure` debounce to 140 ms, ignored height-only changes (`<= 2px` width delta), and skipped redundant `.clip_tree.column` / `.totals_tree.column` writes when width/minwidth are unchanged.
  - Applied `theme.bind_debounced_width_configure` across all dialogs, debounced `ReTranscribeDialog` canvas `scrollregion`, and removed `RosterDialog`'s duplicate inner-width `<Configure>` update.
  - Marshaled `Stage3Tab._on_vault_state_changed` and `VaultStatusChip._on_vault_notified` off background threads onto Tk main-thread polling, and ensured `Stage2Tab` / `Stage3Tab` close auto-owned `VoiceVault` instances and cancel timers/listeners in `destroy()`.
- **`gui/vault_dialog.py` & `scribe_core/totp_manager.py` & `scribe_core/voice_vault.py`:**
  - Added double-submit / double-Enter / `_next_pending` / `WM_DELETE_WINDOW` guards and mid-flight abort safety (`_aborted_event`, re-locking if `UnlockVaultDialog` is destroyed mid-unlock; pre-validating Step 2 TOTP code before writing vault files in `VoiceVault.initialize` via `TOTPManager.verify_initial_code`; stopping `_AsyncStrengthEvaluator` cleanly on worker errors).
  - Fixed 64-bit Win32 `ctypes` signatures at module scope in `WindowsSessionLockHook`, added a Win32 event wake handle (`CreateEventW`/`SetEvent`) so `VoiceVault.close()` joins `_auto_lock_loop` and `_wts_hook` immediately, and restricted `gc.collect()` in `VoiceVault.lock()` and test teardown (`tests/conftest.py`) to the main thread so background threads never delete Tk objects (`0x80000003` / `0xc0000008`).
- **`tests/conftest.py`, `tests/test_dialog_geometry_and_scaling.py`, `tests/test_dialog_label_wrapping.py`, `tests/test_clip_resolution_viewer_maximize_vault_gate.py`, `tests/test_resize_and_passphrase_flicker.py`:**
  - Isolated `test_dialog_geometry_and_scaling.py` (5) and `test_dialog_label_wrapping.py` (5) in clean per-file subprocesses during multi-file pytest runs so transient in-process Windows Tcl `tk8.6/*.tcl` read failures after prior `tk.Tk()` destroy cycles no longer cause them to skip (`30` skips -> `20` skips).
  - Added regression tests (`test_03`–`test_06`) for double submit/Enter, `<Escape>`/close consistency & half-state prevention, stale strength discard, wrong-passphrase throttle persistence, worker exceptions, and maximized/normal launch restore.

---

## 4. Before / After Measurements

| Place / Scenario | Before | After |
|---|---|---|
| `Main Window Stage 2` (max + restore) | `scrollregion=4`, `save_settings=2` | `scrollregion=2`, `save_settings=0`, `theme=0`, `dwm=0`, `tv_rebuilds=0` |
| `Main Window Stage 3` (max + restore) | `tv_column=40`, `scrollregion=4`, `save_settings=2` | `tv_column=8`, `scrollregion=2`, `save_settings=0`, `theme=0`, `dwm=0` |
| `Main Window Stage 3` (6 drag steps) | `tv_column=120`, `scrollregion=12`, `save_settings=6` | `tv_column=28`, `scrollregion=6`, `save_settings=1`, `theme=0`, `dwm=0` |
| `UnlockVaultDialog` typing (20+ chars) | sync path (`widgets_destroyed=11` on submit) | `strength_on_ui=0`, `kdf_on_ui=0`, `max_ui_block=1.52 ms` |
| `UnlockVaultDialog` resize & submit | `wraplength=16` on resize; submit `kdf_on_ui=1`, `max_ui_block=709.56 ms` | `wraplength=0` on resize; submit `kdf_on_ui=0`, `max_ui_block=5.47 ms`, visible `"Unlocking…"` |
| `InitializeVaultDialog` typing & submit | `strength_on_ui=25`; submit crashed (`TypeError: foreground`) | `strength_on_ui=0`, `kdf_on_ui=0`, submit succeeded asynchronously |
| `ChangePassphraseDialog` typing & submit | `strength_on_ui=25`; submit crashed (`TypeError: foreground`) | `strength_on_ui=0`, `kdf_on_ui=0`, `max_ui_block=13.71 ms`, submit succeeded |
| `TranscriptEditorDialog` max + restore + resize | `wraplength=8`, `save_settings=1` | `dwm=0`, `theme=0`, `wraplength=4`, `save_settings=0` |
| `EventRoster` / `SessionConfig` / `Reidentify` resize | `wraplength`: `6` / `6` / `12` | `wraplength`: `3` / `3` / `4`, `dwm=0`, `theme=0` |

---

## 5. Verification

- Regression suite [tests/test_resize_and_passphrase_flicker.py](../../tests/test_resize_and_passphrase_flicker.py): **`6 passed in 22.17s`** (`test_01`–`test_06`, `0 failed`, `0 skipped`).
- Clip resolution, viewer maximize & vault gate suite [tests/test_clip_resolution_viewer_maximize_vault_gate.py](../../tests/test_clip_resolution_viewer_maximize_vault_gate.py): **`8 passed in 10.77s`** (`0 failed`).
- Combined Tk/dialog/canary check with `-X faulthandler` (`test_clip_resolution_viewer_maximize_vault_gate.py`, `test_design_system_v2.py`, `test_dialog_label_wrapping.py`, `test_event_folder_canary.py`): **`21 passed in 18.62s`**.
- Full pytest run across `tests/` with **zero exclusions** (`pytest tests/ -v --tb=short -rs`): **`382 passed, 1 failed, 20 skipped, 12 subtests passed in 259.20s`**:
  - **1 failure:** `tests/test_stage2_acceptance.py::test_elevate_and_devx` failed (`AssertionError: Elevate videos directory not found: D:\Events\17.ElevateUai_cybersecurity\Photos-1-001\Videos`), while `test_media_separation_and_undo` and `test_manifest` passed.
  - **20 skips:** `test_qt_prototype.py` (8: PySide6 not installed), `test_stage3_acceptance.py` (1: legacy test touching real `D:\Events`), `test_vault_v4_enrollment.py` (11: `RUN_SLOW_TESTS=1` neural inference tests).
  - **0 skips** from `test_dialog_geometry_and_scaling.py` (5/5 passed) and `test_dialog_label_wrapping.py` (5/5 passed).

## 6. Rollback

Revert touched files in `gui/`, `scribe_core/`, and `tests/`.
