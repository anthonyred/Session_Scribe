"""
gui_qt/controllers/demo_controller.py

Pure-Python controller backing the Q1 --demo screen (zero PySide6 imports).
Provides synthetic 200-event folder scanning, 60-clip manifest loading (real os.listdir +
json.load on temp dirs), 10,000-row transcript generation, and form validation.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Tuple


class DemoController:
    """Synthetic data & async loader logic for Q1 verification."""

    def validate_event_name(self, value: str) -> str:
        v = (value or "").strip()
        if not v:
            return "Event name is required."
        if len(v) < 3:
            return "Use at least 3 characters."
        return ""

    @staticmethod
    def generate_transcript_rows(count: int = 10_000) -> List[Tuple[str, str, str, str]]:
        """Generate synthetic (line_no, speaker, timestamp, text) tuples."""
        speakers = ("S01", "S02", "S03", "S04")
        rows: List[Tuple[str, str, str, str]] = []
        for i in range(count):
            sec = i * 2
            hh = sec // 3600
            mm = (sec % 3600) // 60
            ss = sec % 60
            rows.append((
                str(i + 1),
                speakers[i % 4],
                f"{hh:02d}:{mm:02d}:{ss:02d}",
                f"Synthetic utterance #{i + 1} for virtualized QAbstractTableModel scroll test.",
            ))
        return rows

    @staticmethod
    def create_synthetic_workspace() -> Dict[str, str]:
        """Create a temp directory with 200 synthetic event folders and one 60-clip manifest."""
        root = tempfile.mkdtemp(prefix="ss_q1_demo_")
        events_dir = os.path.join(root, "events_200")
        os.makedirs(events_dir, exist_ok=True)
        for i in range(200):
            os.makedirs(os.path.join(events_dir, f"{i + 1:03d}.Synthetic Event {i + 1}"), exist_ok=True)

        ev60 = os.path.join(events_dir, "001.Synthetic Event 1")
        scribe_dir = os.path.join(ev60, "scribe")
        os.makedirs(scribe_dir, exist_ok=True)
        now = datetime(2026, 12, 29, 9, 0, 0)
        clips = [
            {
                "name": f"VID_{i + 1:03d}.mp4",
                "path": os.path.join(ev60, "data", "Videos", f"VID_{i + 1:03d}.mp4"),
                "duration": 120.0,
                "start_time": (now + timedelta(minutes=i * 3)).isoformat(),
            }
            for i in range(60)
        ]
        manifest_path = os.path.join(scribe_dir, "manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "version": "1.0",
                    "event_root": ev60,
                    "event": {"name": "Synthetic 60-Clip Event", "date": "29 December 2026"},
                    "sessions": [{"session_id": 1, "speaker": "S01", "clips": clips, "photos": []}],
                },
                f,
                indent=2,
            )
        return {"root": root, "events_dir": events_dir, "manifest_path": manifest_path}

    @staticmethod
    def cleanup_synthetic_workspace(root: str) -> None:
        if root and os.path.isdir(root):
            shutil.rmtree(root, ignore_errors=True)

    @staticmethod
    def scan_and_load_worker(
        emit_progress: Callable[[int, str], None],
        cancel_token: Any,
        events_dir: str,
        manifest_path: str,
        simulate_error: bool = False,
        step_delay_s: float = 0.0,
    ) -> Dict[str, Any]:
        """Worker-thread function performing os.listdir + json.load with progress & cancel."""
        emit_progress(10, "Scanning synthetic event folders...")
        if simulate_error:
            raise RuntimeError("Simulated worker failure (expected demo error).")
        entries = sorted(
            d for d in os.listdir(events_dir)
            if os.path.isdir(os.path.join(events_dir, d)) and not d.startswith("_")
        )
        if step_delay_s > 0:
            time.sleep(step_delay_s)
        if cancel_token.is_cancelled:
            return {}
        emit_progress(55, f"Found {len(entries)} events — loading 60-clip manifest...")
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if step_delay_s > 0:
            time.sleep(step_delay_s)
        if cancel_token.is_cancelled:
            return {}
        clip_count = sum(len(s.get("clips", [])) for s in data.get("sessions", []))
        emit_progress(100, f"Loaded {len(entries)} events and {clip_count} clips.")
        return {
            "event_count": len(entries),
            "clip_count": clip_count,
            "event_name": (data.get("event") or {}).get("name", ""),
        }
