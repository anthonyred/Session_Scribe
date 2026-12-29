"""gui_qt/views/placeholders.py — Lazy-loaded placeholder tab pages for Q1."""

from __future__ import annotations

from typing import Optional

from PySide6.QtWidgets import QVBoxLayout, QWidget

from ..theme.tokens import SPACE
from .components import Card, EmptyState


class StagePlaceholderPage(QWidget):
    """Placeholder page for Stage 2, Stage 3, Stage 4 (Soon), and Stage 5 (Soon)."""

    def __init__(self, title: str, subtitle: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SPACE["xl"], SPACE["xl"], SPACE["xl"], SPACE["xl"])
        card = Card(self, padding=SPACE["xxl"])
        card.body_layout.addWidget(EmptyState(title, subtitle, card))
        lay.addWidget(card)
        lay.addStretch(1)
