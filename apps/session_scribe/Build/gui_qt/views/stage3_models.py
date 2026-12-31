"""
gui_qt/views/stage3_models.py

Virtualized QAbstractTableModel for the Stage 3 clip table.
Handles 60 to 500+ clips smoothly with single-row dataChanged updates.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QBrush, QColor

from ..controllers.stage3_controller import ClipRow


class Stage3ClipTableModel(QAbstractTableModel):
    """Virtualized table model backing Stage 3's QTableView."""

    HEADERS = (
        "#",
        "Clip",
        "Speaker",
        "Spk#",
        "Duration",
        "Status",
        "Progress",
        "Engine",
        "Time",
        "Failover",
        "Approval",
    )

    def __init__(self, rows: Optional[Sequence[ClipRow]] = None, mode: str = "light", parent=None) -> None:
        super().__init__(parent)
        self._rows: List[ClipRow] = list(rows or [])
        self._row_by_stem: Dict[str, int] = {r.stem: i for i, r in enumerate(self._rows)}
        self._mode = mode

    def set_theme_mode(self, mode: str) -> None:
        self._mode = mode
        if self._rows:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._rows) - 1, len(self.HEADERS) - 1),
                [Qt.ItemDataRole.BackgroundRole],
            )

    def set_rows(self, rows: Sequence[ClipRow]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._row_by_stem = {r.stem: i for i, r in enumerate(self._rows)}
        self.endResetModel()

    def rows(self) -> List[ClipRow]:
        return list(self._rows)

    def clip_at(self, row: int) -> Optional[ClipRow]:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def update_clip(self, stem: str, **updates: Any) -> bool:
        idx = self._row_by_stem.get(stem)
        if idx is None:
            return False
        rec = self._rows[idx]
        for k, v in updates.items():
            if hasattr(rec, k):
                setattr(rec, k, v)
        left = self.index(idx, 0)
        right = self.index(idx, len(self.HEADERS) - 1)
        self.dataChanged.emit(left, right)
        return True

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self.HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(self.HEADERS):
            return self.HEADERS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        r = self._rows[index.row()]
        col = index.column()

        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return str(r.index)
            if col == 1:
                return r.name
            if col == 2:
                return r.speaker
            if col == 3:
                return str(r.speaker_count)
            if col == 4:
                return r.duration_text
            if col == 5:
                return r.status_display
            if col == 6:
                return f"{int(round(r.progress_pct))}%"
            if col == 7:
                return r.engine
            if col == 8:
                return r.time_taken_text
            if col == 9:
                return r.failover_text
            if col == 10:
                return r.approval_display

        if role == Qt.ItemDataRole.TextAlignmentRole:
            if col in (0, 3, 4, 6, 7, 8, 9):
                return int(Qt.AlignmentFlag.AlignCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        if role == Qt.ItemDataRole.ToolTipRole:
            if col == 1:
                return r.path or r.name
            if col == 5 and r.error_message:
                return r.error_message
            return None

        if role == Qt.ItemDataRole.BackgroundRole:
            is_dark = self._mode == "dark"
            if r.status in ("Failed", "File missing"):
                return QBrush(QColor("#3D1E22" if is_dark else "#FEE2E2"))
            if r.status in ("Running", "Transcribing…", "Diarizing", "Identifying"):
                return QBrush(QColor("#1A2E44" if is_dark else "#DBEAFE"))
            return None

        return None
