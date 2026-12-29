"""gui_qt/views/stage2_models.py — Virtualized QAbstractTableModel classes for Stage 2."""

from __future__ import annotations

from typing import Any, List, Optional, Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtWidgets import QWidget

from scribe_core.session_grouper import PhotoInfo, SessionInfo


class SessionsTableModel(QAbstractTableModel):
    HEADERS = ("#", "Speaker", "Mode", "Clips", "Photos", "Start", "End")

    def __init__(self, sessions: Optional[Sequence[SessionInfo]] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._rows: List[SessionInfo] = list(sessions or ())

    def set_sessions(self, sessions: Sequence[SessionInfo]) -> None:
        self.beginResetModel()
        self._rows = list(sessions)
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
        s = self._rows[index.row()]
        col = index.column()
        if col == 0:
            return str(s.session_id)
        if col == 1:
            return s.speaker_name
        if col == 2:
            return "Panel" if (s.session_type == "panel" or getattr(s, "speaker_mode", "single") == "panel") else "Solo"
        if col == 3:
            return str(len(s.clips))
        if col == 4:
            return str(len(s.photos))
        if col == 5:
            return s.start_time.strftime("%H:%M:%S") if s.start_time else "--"
        if col == 6:
            return s.end_time.strftime("%H:%M:%S") if s.end_time else "--"
        return None


class PhotosTableModel(QAbstractTableModel):
    HEADERS = ("Photo", "Timestamp", "Assigned Speaker", "Status")

    def __init__(self, photos: Optional[Sequence[PhotoInfo]] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._rows: List[PhotoInfo] = list(photos or ())

    def set_photos(self, photos: Sequence[PhotoInfo]) -> None:
        self.beginResetModel()
        self._rows = list(photos)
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
        p = self._rows[index.row()]
        col = index.column()
        if col == 0:
            return p.filename
        if col == 1:
            return p.timestamp.strftime("%Y-%m-%d %H:%M:%S") if p.timestamp else "--"
        if col == 2:
            return p.assigned_speaker or "(unassigned)"
        if col == 3:
            return p.assignment_status or "Unassigned"
        return None
