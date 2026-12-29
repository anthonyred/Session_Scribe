"""gui_qt/views/about_dialog.py — Instant About dialog using pre-decoded cached logo."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from .. import APP_AUTHOR, APP_NAME, APP_VERSION
from ..theme.manager import get_cached_logo_pixmap
from ..theme.tokens import SPACE
from .components import PrimaryButton


class AboutDialog(QDialog):
    """Opens instantly with the pre-cached logo pixmap and native window flags."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"About {APP_NAME}")
        self.setModal(True)
        self.setMinimumWidth(420)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.WindowCloseButtonHint
            & ~Qt.WindowType.WindowContextHelpButtonHint
        )

        lay = QVBoxLayout(self)
        lay.setContentsMargins(SPACE["xl"], SPACE["xl"], SPACE["xl"], SPACE["xl"])
        lay.setSpacing(SPACE["md"])

        top = QHBoxLayout()
        top.setSpacing(SPACE["lg"])
        logo_lbl = QLabel()
        pm = get_cached_logo_pixmap(72)
        if not pm.isNull():
            logo_lbl.setPixmap(pm)
        logo_lbl.setFixedSize(72, 72)
        top.addWidget(logo_lbl)

        meta = QVBoxLayout()
        meta.setSpacing(4)
        title = QLabel(APP_NAME)
        title.setProperty("ssRole", "pageTitle")
        ver = QLabel(f"Version {APP_VERSION}  (PySide6 Qt Shell — Phase Q1)")
        ver.setProperty("ssRole", "muted")
        copy_lbl = QLabel(f"© 2026 {APP_AUTHOR}. All rights reserved.")
        copy_lbl.setProperty("ssRole", "hint")
        meta.addWidget(title)
        meta.addWidget(ver)
        meta.addWidget(copy_lbl)
        top.addLayout(meta, 1)
        lay.addLayout(top)

        desc = QLabel(
            "Local-first transcription and speaker identification desktop app. "
            "Tk remains the default launcher while the Qt migration is phased in."
        )
        desc.setWordWrap(True)
        desc.setProperty("ssRole", "muted")
        lay.addWidget(desc)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = PrimaryButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)
