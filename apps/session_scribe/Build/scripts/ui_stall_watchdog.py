"""
scripts/ui_stall_watchdog.py

Headless/synthetic UI-thread stall watchdog & profiler for the current Tkinter app.
Logs every UI-thread callback or operation exceeding 50 ms along with its call stack.

Measures:
  1. App startup (construction + first paint/update)
  2. Tab switches (Stage 2 -> Stage 3 -> Stage 4 -> Stage 5 -> Stage 2)
  3. Window resize & maximize/restore
  4. Scrolling the Stage 3 clip/transcript table (60 synthetic clips)
  5. Loading a 10,000-line synthetic transcript into TranscriptEditorDialog
  6. "Scan Events" dialog against 200 synthetic event folders (temp dir, NOT D:\\Events)
  7. Opening each dialog (synthetic Vault & temp event only)

Strictly synthetic: never opens the real Voice Vault or touches D:\\Events.
"""

from __future__ import annotations

import functools
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BUILD_ROOT = os.path.dirname(SCRIPT_DIR)
if BUILD_ROOT not in sys.path:
    sys.path.insert(0, BUILD_ROOT)

os.environ["SESSION_SCRIBE_TEST_MODE"] = "1"

STALL_THRESHOLD_MS = 50.0


class StallRecord:
    __slots__ = ("scenario", "label", "duration_ms", "stack_top")

    def __init__(self, scenario: str, label: str, duration_ms: float, stack_top: str):
        self.scenario = scenario
        self.label = label
        self.duration_ms = duration_ms
        self.stack_top = stack_top


class UIStallWatchdog:
    def __init__(self, threshold_ms: float = STALL_THRESHOLD_MS):
        self.threshold_ms = threshold_ms
        self.records: List[StallRecord] = []
        self.current_scenario = "init"
        self.scenario_totals_ms: Dict[str, float] = {}
        self._orig_register = None

    def record(self, label: str, duration_ms: float, stack_top: str = "") -> None:
        if duration_ms >= self.threshold_ms:
            self.records.append(StallRecord(self.current_scenario, label, duration_ms, stack_top))

    def measure_scenario(self, name: str, fn: Callable[[], Any]) -> Any:
        prev = self.current_scenario
        self.current_scenario = name
        t0 = time.perf_counter()
        try:
            return fn()
        finally:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.scenario_totals_ms[name] = self.scenario_totals_ms.get(name, 0.0) + dt_ms
            if dt_ms >= self.threshold_ms:
                tb = "".join(traceback.format_stack(limit=6)[:-1]).strip().splitlines()
                top = tb[-1].strip() if tb else name
                self.records.append(StallRecord(name, f"[scenario] {name}", dt_ms, top))
            self.current_scenario = prev

    def install_tk_callback_hook(self) -> None:
        if self._orig_register is not None:
            return
        self._orig_register = tk.Misc._register
        wd = self

        @functools.wraps(self._orig_register)
        def wrapped_register(self_widget, func, subst=None, needcleanup=1):
            cb_name = getattr(func, "__qualname__", getattr(func, "__name__", repr(func)))

            @functools.wraps(func)
            def timed_func(*args, **kwargs):
                t0 = time.perf_counter()
                try:
                    return func(*args, **kwargs)
                finally:
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    if dt_ms >= wd.threshold_ms:
                        src = ""
                        code = getattr(func, "__code__", None)
                        if code is not None:
                            rel = code.co_filename
                            if rel.startswith(BUILD_ROOT):
                                rel = os.path.relpath(rel, BUILD_ROOT)
                            src = f"{rel}:{code.co_firstlineno}"
                        wd.record(f"cb:{cb_name}", dt_ms, src)

            return wd._orig_register(self_widget, timed_func, subst, needcleanup)

        tk.Misc._register = wrapped_register

    def uninstall_tk_callback_hook(self) -> None:
        if self._orig_register is not None:
            tk.Misc._register = self._orig_register
            self._orig_register = None

    def summary(self) -> Dict[str, Any]:
        grouped: Dict[str, List[StallRecord]] = defaultdict(list)
        for r in self.records:
            grouped[r.label].append(r)

        ranked = []
        for label, items in grouped.items():
            total = sum(i.duration_ms for i in items)
            mx = max(i.duration_ms for i in items)
            scenarios = sorted({i.scenario for i in items})
            loc = items[0].stack_top
            ranked.append({
                "label": label,
                "count": len(items),
                "total_ms": round(total, 1),
                "max_ms": round(mx, 1),
                "scenarios": scenarios,
                "location": loc,
            })
        ranked.sort(key=lambda x: x["total_ms"], reverse=True)
        return {
            "threshold_ms": self.threshold_ms,
            "scenario_totals_ms": {k: round(v, 1) for k, v in self.scenario_totals_ms.items()},
            "stalls_over_threshold": len(self.records),
            "ranked_top10": ranked[:10],
            "ranked_all": ranked,
        }


def _create_synthetic_event(base_dir: str, num_clips: int = 60) -> Dict[str, str]:
    from scribe_core.event_paths import derive_event_paths
    from scribe_core.manifest import EventDetails, ManifestManager
    from scribe_core.session_grouper import ClipInfo, SessionInfo

    ev_root = os.path.join(base_dir, "Synth_Event_2026")
    paths = derive_event_paths(ev_root)
    for k in ("data", "videos", "photos", "scribe", "transcripts", "state", "logs", "combined"):
        os.makedirs(paths[k], exist_ok=True)

    now = datetime(2026, 12, 29, 9, 0, 0)
    clips = []
    for i in range(num_clips):
        fname = f"VID_{i+1:03d}.mp4"
        fp = os.path.join(paths["videos"], fname)
        with open(fp, "wb") as f:
            f.write(b"\x00" * 64)
        st = now + timedelta(minutes=i * 3)
        c = ClipInfo(fname, fp, st, 120.0, st + timedelta(seconds=120), speaker_name=f"S{(i % 4) + 1:02d}")
        clips.append(c)

    sess = SessionInfo(session_id=1, speaker_name="S01", clips=clips, start_time=now, end_time=now + timedelta(minutes=num_clips * 3))
    ev = EventDetails(event_name="Synthetic Watchdog Event", date="29 December 2026", organiser="Synth", venue="Lab")
    ManifestManager.save_manifest(paths["scribe"], ev, [sess], [], {"session_gap_threshold_seconds": 600.0}, event_root=ev_root)

    # 10,000-line synthetic transcript
    tx_path = os.path.join(paths["transcripts"], "VID_001.txt")
    with open(tx_path, "w", encoding="utf-8") as f:
        f.write("Session Scribe Transcript\nClip: VID_001.mp4\nSpeaker: S01\n\n")
        for line_no in range(1, 10001):
            hh = line_no // 3600
            mm = (line_no % 3600) // 60
            ss = line_no % 60
            f.write(f"[S0{(line_no % 3) + 1}] [{hh:02d}:{mm:02d}:{ss:02d} - {hh:02d}:{mm:02d}:{ss:02d}] Synthetic transcript line number {line_no} for UI scroll benchmark.\n")
    paths["tx_10k"] = tx_path
    return paths


def _create_200_synthetic_events(base_dir: str) -> str:
    events_root = os.path.join(base_dir, "Synth_Events_200")
    os.makedirs(events_root, exist_ok=True)
    for i in range(200):
        os.makedirs(os.path.join(events_root, f"{i+1:03d}.Synthetic Event {i+1}"), exist_ok=True)
    return events_root


def run_benchmark() -> Dict[str, Any]:
    from scribe_core.voice_vault import VoiceVault
    from gui import stage2_tab as s2_mod
    from gui.app import SessionScribeApp
    from gui.stage3_tab import TranscriptEditorDialog, ReTranscribeDialog
    from gui.vault_dialog import (
        InitializeVaultDialog,
        UnlockVaultDialog,
        ForgotPassphraseDialog,
    )
    from gui.enrollment_dialog import VoiceProfileEnrollmentDialog
    from gui.event_roster_dialog import EventRosterDialog
    from gui.session_config_dialog import SessionConfigDialog
    from gui.reidentify_dialog import ReidentifyDialog

    tmp = tempfile.mkdtemp(prefix="ss_ui_watchdog_")
    wd = UIStallWatchdog(threshold_ms=STALL_THRESHOLD_MS)
    vault_dir = os.path.join(tmp, "vault")
    os.makedirs(vault_dir, exist_ok=True)
    vault = VoiceVault(keys_dir=vault_dir, time_cost=1, memory_cost=1024, parallelism=2)
    paths = _create_synthetic_event(tmp, num_clips=60)
    events_200 = _create_200_synthetic_events(tmp)

    app = None
    try:
        wd.install_tk_callback_hook()

        # 1. Startup
        def do_startup():
            nonlocal app
            app = SessionScribeApp()
            app.withdraw()
            app.update_idletasks()
            app.deiconify()
            app.update()

        with patch("gui.app.VoiceVault", return_value=vault), \
             patch("gui.stage2_tab.EVENTS_ROOT", events_200), \
             patch("gui.ui_settings.save_ui_settings"):
            wd.measure_scenario("1_startup", do_startup)

            # Load synthetic 60-clip event
            def do_load_event():
                app.stage2_tab._apply_event_folder(paths["event_root"], ask_parent=False)
                app.update()

            wd.measure_scenario("1b_load_60clip_event", do_load_event)

            # 2. Tab switches
            def do_tabs():
                for idx in (1, 2, 3, 0, 1, 0):
                    app.notebook.select(idx)
                    app.update()

            wd.measure_scenario("2_tab_switches", do_tabs)

            # 3. Window resize / maximize
            def do_resize():
                app.notebook.select(1)
                app.update()
                app.state("zoomed")
                app.update()
                app.state("normal")
                app.update()
                for w, h in ((1120, 680), (1280, 740), (1440, 860), (1200, 720)):
                    app.geometry(f"{w}x{h}+30+30")
                    app.update()

            wd.measure_scenario("3_resize_and_maximize", do_resize)

            # 4. Scrolling Stage 3 transcript/clip table
            def do_scroll():
                app.notebook.select(1)
                app.update()
                tv = app.stage3_tab.clip_tree
                for frac in (0.0, 0.25, 0.5, 0.75, 1.0, 0.5, 0.0):
                    tv.yview_moveto(frac)
                    app.update()

            wd.measure_scenario("4_scroll_stage3_table", do_scroll)

            # 5. Loading a 10,000-line synthetic transcript
            def do_10k_transcript():
                dlg = TranscriptEditorDialog(
                    app,
                    app.stage3_tab,
                    {"name": "VID_001.mp4", "speaker": "S01"},
                    paths["tx_10k"],
                    r"scribe\transcripts",
                    paths,
                )
                dlg.update()
                dlg.destroy()
                app.update()

            wd.measure_scenario("5_load_10k_transcript", do_10k_transcript)

            # 6. Scan Events dialog with 200 synthetic events (auto-close after populating)
            def do_scan_200():
                def auto_close():
                    time.sleep(0.05)
                    try:
                        for w in app.winfo_children():
                            if isinstance(w, tk.Toplevel) and w.title() == "Select Event":
                                w.after(10, w.destroy)
                                return
                    except Exception:
                        pass
                # Patch wait_window to return immediately after update
                orig_wait = tk.Toplevel.wait_window
                def fast_wait(self_w, window=None):
                    self_w.update()
                    self_w.destroy()
                with patch.object(tk.Toplevel, "wait_window", fast_wait):
                    app.stage2_tab._scan_events_dialog()

            wd.measure_scenario("6_scan_200_events", do_scan_200)

            # 7. Opening each dialog (auto-close without blocking)
            from scribe_core.vault_v2 import VaultV2StorageEngine
            from scribe_core.enrollment_manager import EnrollmentManager
            from scribe_core.event_roster_manager import EventRosterManager
            from scribe_core.identification_engine import SpeakerCluster

            synth_storage = VaultV2StorageEngine(vault)
            synth_enroll = EnrollmentManager(synth_storage)
            synth_roster_mgr = EventRosterManager(synth_storage)
            vault.initialize("synthetic willow pebble harbor crystal lantern")

            dialog_specs = [
                ("7a_about_dialog", lambda: app._show_about_dialog()),
                ("7b_init_vault_dialog", lambda: InitializeVaultDialog(app, vault)),
                ("7c_unlock_vault_dialog", lambda: UnlockVaultDialog(app, vault)),
                ("7d_forgot_passphrase_dialog", lambda: ForgotPassphraseDialog(app, vault)),
                ("7e_enrollment_dialog", lambda: VoiceProfileEnrollmentDialog(app, synth_enroll, notify_fn=lambda *a: None, confirm_fn=lambda *a: False)),
                ("7f_retranscribe_dialog", lambda: ReTranscribeDialog(app, [{"name": "VID_001.mp4", "duration": 120.0, "speaker": "S01", "file_size_bytes": 100000}], on_start_callback=lambda *a, **kw: None, event_root=paths["event_root"], vault=vault)),
            ]
            for dname, factory in dialog_specs:
                def run_dlg(fac=factory):
                    try:
                        with patch.object(tk.Toplevel, "wait_window", lambda self_w, window=None: (self_w.update(), self_w.destroy())):
                            res = fac()
                            if isinstance(res, tk.Toplevel) and res.winfo_exists():
                                res.update()
                                res.destroy()
                            app.update()
                    except Exception as exc:
                        print(f"  [note] {dname} raised {type(exc).__name__}: {exc}")
                wd.measure_scenario(dname, run_dlg)

            # Extra dialogs with specific constructor args
            def run_reid():
                try:
                    c = SpeakerCluster(cluster_id="C01", total_duration_sec=12.0, clips=["VID_001.mp4"], is_unidentified=True)
                    with patch.object(tk.Toplevel, "wait_window", lambda self_w, window=None: (self_w.update(), self_w.destroy())):
                        dlg = ReidentifyDialog(
                            app,
                            clusters=[c],
                            event_roster=[],
                            has_acoustic_data=True,
                        )
                        if dlg.winfo_exists():
                            dlg.update()
                            dlg.destroy()
                except Exception as exc:
                    print(f"  [note] 7g_reidentify_dialog raised {type(exc).__name__}: {exc}")

            wd.measure_scenario("7g_reidentify_dialog", run_reid)

            def run_session_cfg():
                try:
                    from scribe_core.session_grouper import SessionInfo
                    sess = SessionInfo(session_id=1, speaker_name="S01", clips=[])
                    with patch.object(tk.Toplevel, "wait_window", lambda self_w, window=None: (self_w.update(), self_w.destroy())):
                        dlg = SessionConfigDialog(app, sess, event_roster=[], on_save_callback=lambda *a: None)
                        if dlg.winfo_exists():
                            dlg.update()
                            dlg.destroy()
                except Exception as exc:
                    print(f"  [note] 7h_session_config_dialog raised {type(exc).__name__}: {exc}")

            wd.measure_scenario("7h_session_config_dialog", run_session_cfg)

            def run_event_roster():
                try:
                    with patch.object(tk.Toplevel, "wait_window", lambda self_w, window=None: (self_w.update(), self_w.destroy())):
                        dlg = EventRosterDialog(app, "evt_synth_01", synth_roster_mgr, on_save_callback=lambda *a: None)
                        if dlg.winfo_exists():
                            dlg.update()
                            dlg.destroy()
                except Exception as exc:
                    print(f"  [note] 7i_event_roster_dialog raised {type(exc).__name__}: {exc}")

            wd.measure_scenario("7i_event_roster_dialog", run_event_roster)

    finally:
        wd.uninstall_tk_callback_hook()
        if app is not None:
            try:
                app.destroy()
            except Exception:
                pass
        vault.close()
        shutil.rmtree(tmp, ignore_errors=True)

    return wd.summary()


def main() -> int:
    summary = run_benchmark()
    print("=== Session Scribe Tk UI Stall Watchdog Summary ===")
    print(f"Threshold: {summary['threshold_ms']} ms | Total stalls logged: {summary['stalls_over_threshold']}")
    print("\n--- Scenario Total Durations (ms) ---")
    for k, v in summary["scenario_totals_ms"].items():
        print(f"  {k:<30s} {v:9.1f} ms")
    print("\n--- Top 10 Stalls Ranked by Total Blocked Time ---")
    for idx, row in enumerate(summary["ranked_top10"], 1):
        print(f"  {idx:2d}. {row['label']:<38s} | total={row['total_ms']:8.1f} ms | max={row['max_ms']:7.1f} ms | n={row['count']} | {row['location']}")
    if "--json" in sys.argv:
        out_idx = sys.argv.index("--json") + 1
        if out_idx < len(sys.argv):
            out_path = sys.argv[out_idx]
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(summary, f, indent=2)
            print(f"\nSaved JSON report to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
