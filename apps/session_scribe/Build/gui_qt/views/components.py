"""
gui_qt/views/components.py

Session Scribe Qt Design System Components:
  - Card, SectionHeader
  - PrimaryButton, SecondaryButton, DangerButton
  - TextField (label + input + inline hint/error with reserved fixed height, no layout jumping)
  - Banner (info / warn / error / success)
  - Badge
  - ProgressBar (with stage label + subtle 150 ms QPropertyAnimation)
  - EmptyState
  - Toast (subtle 150 ms fade animation)
  - TranscriptTableModel (QAbstractTableModel for 10,000+ smooth virtualized rows)
"""

from __future__ import annotations

from typing import Any, List, Optional, Sequence, Tuple

from PySide6.QtCore import (
    QAbstractTableModel,
    QEasingCurve,
    QModelIndex,
    QPropertyAnimation,
    QSize,
    Qt,
    QTimer,
)
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..theme.manager import get_icon_path
from ..theme.tokens import MOTION, SPACE


class Card(QFrame):
    """Elevated surface container following design-system radius & border tokens."""

    def __init__(self, parent: Optional[QWidget] = None, padding: int = SPACE["lg"]) -> None:
        super().__init__(parent)
        self.setProperty("ssRole", "card")
        self.setObjectName("ssCard")
        self.body_layout = QVBoxLayout(self)
        self.body_layout.setContentsMargins(padding, padding, padding, padding)
        self.body_layout.setSpacing(SPACE["sm"])


class SectionHeader(QWidget):
    """Section heading with optional subtitle."""

    def __init__(self, title: str, subtitle: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        self.title_label = QLabel(title)
        self.title_label.setProperty("ssRole", "sectionTitle")
        lay.addWidget(self.title_label)
        self.subtitle_label = QLabel(subtitle)
        self.subtitle_label.setProperty("ssRole", "hint")
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setVisible(bool(subtitle))
        lay.addWidget(self.subtitle_label)


class _RoleButton(QPushButton):
    def __init__(self, text: str, role: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setProperty("ssRole", role)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)


class PrimaryButton(_RoleButton):
    def __init__(self, text: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(text, "primary", parent)


class SecondaryButton(_RoleButton):
    def __init__(self, text: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(text, "secondary", parent)


class DangerButton(_RoleButton):
    def __init__(self, text: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(text, "danger", parent)


class TextField(QWidget):
    """
    Labelled input with inline hint/error slot.
    The message label has a reserved fixed height so showing/clearing errors NEVER jumps layout.
    """

    def __init__(
        self,
        label: str,
        placeholder: str = "",
        hint: str = "",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._default_hint = hint
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(SPACE["xs"])

        self.label = QLabel(label)
        self.label.setProperty("ssRole", "fieldLabel")
        lay.addWidget(self.label)

        self.edit = QLineEdit()
        self.edit.setPlaceholderText(placeholder)
        self.edit.setProperty("ssInvalid", "false")
        self.label.setBuddy(self.edit)
        lay.addWidget(self.edit)

        self.message_label = QLabel(hint)
        self.message_label.setProperty("ssRole", "hint")
        self.message_label.setFixedHeight(18)  # Reserved slot — prevents layout jump
        self.message_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.message_label)

    def text(self) -> str:
        return self.edit.text()

    def setText(self, value: str) -> None:
        self.edit.setText(value)

    def set_error(self, message: str) -> None:
        if message:
            self.message_label.setText(message)
            self.message_label.setProperty("ssRole", "errorText")
            self.edit.setProperty("ssInvalid", "true")
        else:
            self.message_label.setText(self._default_hint)
            self.message_label.setProperty("ssRole", "hint")
            self.edit.setProperty("ssInvalid", "false")
        self.message_label.style().unpolish(self.message_label)
        self.message_label.style().polish(self.message_label)
        self.edit.style().unpolish(self.edit)
        self.edit.style().polish(self.edit)

    def set_hint(self, hint: str) -> None:
        self._default_hint = hint
        if self.edit.property("ssInvalid") != "true":
            self.message_label.setText(hint)


class Banner(QFrame):
    """Inline status banner with 4 px left accent (info / warn / error / success)."""

    _KINDS = ("info", "warn", "error", "success")

    def __init__(self, text: str, kind: str = "info", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._kind = kind if kind in self._KINDS else "info"
        self.setProperty("ssRole", f"banner-{self._kind}")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(SPACE["md"], SPACE["sm"], SPACE["md"], SPACE["sm"])
        lay.setSpacing(SPACE["sm"])

        self.icon_label = QLabel()
        self.icon_label.setFixedSize(16, 16)
        self._update_icon()
        lay.addWidget(self.icon_label)

        self.text_label = QLabel(text)
        self.text_label.setWordWrap(True)
        lay.addWidget(self.text_label, 1)

    def _update_icon(self) -> None:
        p = get_icon_path(self._kind)
        pm = QIcon(p).pixmap(QSize(16, 16))
        if not pm.isNull():
            self.icon_label.setPixmap(pm)

    def set_message(self, text: str, kind: Optional[str] = None) -> None:
        if kind and kind in self._KINDS and kind != self._kind:
            self._kind = kind
            self.setProperty("ssRole", f"banner-{self._kind}")
            self._update_icon()
            self.style().unpolish(self)
            self.style().polish(self)
        self.text_label.setText(text)

    @property
    def kind(self) -> str:
        return self._kind


class Badge(QLabel):
    """Compact status pill badge."""

    def __init__(self, text: str, kind: str = "neutral", parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setProperty("ssRole", f"badge-{kind}")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def set_kind(self, kind: str) -> None:
        self.setProperty("ssRole", f"badge-{kind}")
        self.style().unpolish(self)
        self.style().polish(self)


class ProgressBar(QWidget):
    """Thin progress bar with stage label and subtle 150 ms animated value updates."""

    def __init__(self, stage: str = "Ready", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(SPACE["xs"])

        top = QHBoxLayout()
        self.stage_label = QLabel(stage)
        self.stage_label.setProperty("ssRole", "fieldLabel")
        self.percent_label = QLabel("0%")
        self.percent_label.setProperty("ssRole", "hint")
        top.addWidget(self.stage_label, 1)
        top.addWidget(self.percent_label)
        lay.addLayout(top)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setTextVisible(False)
        lay.addWidget(self.bar)

        self._anim = QPropertyAnimation(self.bar, b"value", self)
        self._anim.setDuration(MOTION["normal_ms"])
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)

    def set_progress(self, percent: int, stage: Optional[str] = None, animate: bool = True) -> None:
        pct = max(0, min(100, int(percent)))
        if stage is not None:
            self.stage_label.setText(stage)
        self.percent_label.setText(f"{pct}%")
        if animate:
            self._anim.stop()
            self._anim.setStartValue(self.bar.value())
            self._anim.setEndValue(pct)
            self._anim.start()
        else:
            self._anim.stop()
            self.bar.setValue(pct)


class EmptyState(QWidget):
    """Centered empty-state placeholder with bundled SVG icon."""

    def __init__(self, title: str, description: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.setContentsMargins(SPACE["xl"], SPACE["xl"], SPACE["xl"], SPACE["xl"])
        lay.setSpacing(SPACE["sm"])

        icon_lbl = QLabel()
        pm = QIcon(get_icon_path("empty")).pixmap(QSize(40, 40))
        if not pm.isNull():
            icon_lbl.setPixmap(pm)
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(icon_lbl)

        self.title_label = QLabel(title)
        self.title_label.setProperty("ssRole", "sectionTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.title_label)

        self.desc_label = QLabel(description)
        self.desc_label.setProperty("ssRole", "muted")
        self.desc_label.setWordWrap(True)
        self.desc_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.desc_label.setMaximumWidth(480)
        lay.addWidget(self.desc_label)


class Toast(QFrame):
    """Non-blocking toast notification with subtle 150 ms opacity fade."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setProperty("ssRole", "toast")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(SPACE["md"], SPACE["sm"], SPACE["md"], SPACE["sm"])
        self.label = QLabel("")
        lay.addWidget(self.label)

        self._effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._effect)
        self._effect.setOpacity(0.0)

        self._anim = QPropertyAnimation(self._effect, b"opacity", self)
        self._anim.setDuration(MOTION["normal_ms"])
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._fade_out)
        self.hide()

    def show_message(self, message: str, duration_ms: int = 2400) -> None:
        self.label.setText(message)
        self.adjustSize()
        pw = self.parentWidget().width() if self.parentWidget() else 800
        ph = self.parentWidget().height() if self.parentWidget() else 600
        self.move(max(12, pw - self.width() - SPACE["lg"]), max(12, ph - self.height() - SPACE["xl"] - SPACE["md"]))
        self.show()
        self.raise_()
        self._anim.stop()
        self._anim.setStartValue(self._effect.opacity())
        self._anim.setEndValue(1.0)
        self._anim.start()
        self._timer.start(duration_ms)

    def _fade_out(self) -> None:
        self._anim.stop()
        self._anim.setStartValue(self._effect.opacity())
        self._anim.setEndValue(0.0)
        self._anim.start()
        QTimer.singleShot(MOTION["normal_ms"] + 20, self.hide)


class TranscriptTableModel(QAbstractTableModel):
    """Virtualized table model supporting 10,000+ rows with constant-time cell access."""

    HEADERS = ("#", "Speaker", "Time", "Transcript")

    def __init__(self, rows: Optional[Sequence[Tuple[str, str, str, str]]] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._rows: List[Tuple[str, str, str, str]] = list(rows or ())

    def set_rows(self, rows: Sequence[Tuple[str, str, str, str]]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or role != Qt.ItemDataRole.DisplayRole:
            return None
        row = self._rows[index.row()]
        return row[index.column()]
