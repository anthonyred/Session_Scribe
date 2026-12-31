"""
gui_qt/controllers/shell_controller.py

Pure-Python controller for the Qt main shell (zero PySide6 imports).
Owns navigation tab definitions (Phase S3UX stage numbering — labels only;
no code, module, or file renames), text-scale choices, and window geometry validation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Tuple


@dataclass(frozen=True)
class TabSpec:
    key: str
    title: str
    is_placeholder: bool = True
    subtitle: str = ""


class ShellController:
    """Navigation & shell state logic without any Qt dependency."""

    DEFAULT_WIDTH = 1220
    DEFAULT_HEIGHT = 760
    MIN_WIDTH = 960
    MIN_HEIGHT = 600
    TEXT_SCALES: Tuple[Tuple[str, float], ...] = (
        ("85% (Small)", 0.85),
        ("100% (Default)", 1.00),
        ("115% (Large)", 1.15),
        ("125% (Larger)", 1.25),
        ("150% (Extra Large)", 1.50),
    )

    def __init__(self) -> None:
        self._tabs: List[TabSpec] = [
            TabSpec(
                key="stage1",
                title="Stage 1: Setup",
                is_placeholder=False,
                subtitle="Vault-protected APIs & Providers and Voice Profiles.",
            ),
            TabSpec(
                key="stage2",
                title="Stage 2: Event Setup & Separation",
                is_placeholder=False,
                subtitle="Media ingest, session detection, event roster & manifest UUIDs.",
            ),
            TabSpec(
                key="stage3",
                title="Stage 3: Transcription",
                is_placeholder=False,
                subtitle="Transcription, live telemetry, approval & combining.",
            ),
            TabSpec(
                key="stage4",
                title="Stage 4: OCR & Slides (soon)",
                is_placeholder=True,
                subtitle="OCR and slide extraction are planned for a future release.",
            ),
            TabSpec(
                key="stage5",
                title="Stage 5: Tech Document (soon)",
                is_placeholder=True,
                subtitle="Technical document generation is planned for a future release.",
            ),
        ]

    @property
    def tabs(self) -> List[TabSpec]:
        return list(self._tabs)

    def clamp_geometry(self, width: int, height: int) -> Tuple[int, int]:
        return (max(self.MIN_WIDTH, int(width)), max(self.MIN_HEIGHT, int(height)))

    def format_status(self, active_key: str, theme_mode: str, text_scale: float) -> str:
        label = next((t.title for t in self._tabs if t.key == active_key), active_key)
        return f"View: {label}  |  Theme: {theme_mode.capitalize()}  |  Text: {int(round(text_scale * 100))}%"

    def build_save_payload(self, x: int, y: int, width: int, height: int, maximized: bool) -> Dict[str, object]:
        w, h = self.clamp_geometry(width, height)
        return {
            "window_x": int(x),
            "window_y": int(y),
            "window_width": w,
            "window_height": h,
            "window_maximized": bool(maximized),
        }
