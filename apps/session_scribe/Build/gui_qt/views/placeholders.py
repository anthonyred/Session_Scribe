"""gui_qt/views/placeholders.py — Lazy-loaded placeholder tab pages for Q1."""

from __future__ import annotations

from typing import Optional

from PySide6.QtWidgets import QVBoxLayout, QWidget

from ..theme.tokens import SPACE
from .components import Card, EmptyState


class StagePlaceholderPage(QWidget):
    """Placeholder page for Stage 2, Stage 3, Stage 4 (Soon), and Stage 5 (Soon)."""

    def __init__(self, title: str, subtitle: str, theme_mode: str = "light", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SPACE["xl"], SPACE["xl"], SPACE["xl"], SPACE["xl"])
        card = Card(self, padding=SPACE["xxl"])
        self.empty_state = EmptyState(title, subtitle, theme_mode=theme_mode, parent=card)
        card.body_layout.addWidget(self.empty_state)
        lay.addWidget(card)
        lay.addStretch(1)

    def apply_theme(self, mode: str) -> None:
        self.empty_state.apply_theme(mode)
