"""
gui_qt/views/roster_dialogs.py

Phase Q4 Roster & Session Configuration Qt Dialogs:
  - EventRosterDialog (Vault v2 people -> per-event aliases S01, S02, ...)
  - GlobalRosterDialog (per-session speaker roster list)
  - SessionConfigDialog (Solo vs Panel via SegmentedControl)
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import QThreadPool, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QVBoxLayout,
    QWidget,
)

from scribe_core.session_grouper import SessionInfo

from ..controllers.roster_controller import RosterController
from ..theme.tokens import SPACE
from ..workers.async_task import AsyncTask, CancellationToken
from .components import (
    Banner,
    Card,
    PrimaryButton,
    SecondaryButton,
    SectionHeader,
    SegmentedControl,
    TextField,
)


class EventRosterDialog(QDialog):
    """Select enrolled Vault v2 profiles into an event roster with sequential aliases."""

    def __init__(
        self,
        controller: RosterController,
        event_id: str,
        parent: Optional[QWidget] = None,
        on_add_samples: Optional[Callable[[str], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.event_id = event_id
        self._on_add_samples_cb = on_add_samples
        self._pool = QThreadPool.globalInstance()
        self.available_people: List[Dict[str, Any]] = []
        self.event_roster: List[Dict[str, Any]] = []
        self.saved = False

        self.setWindowTitle("Event Speaker Roster — Vault v2")
        self.setMinimumSize(640, 480)
        self.resize(740, 520)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(SPACE["lg"], SPACE["lg"], SPACE["lg"], SPACE["lg"])
        lay.setSpacing(SPACE["sm"])
        self.banner = Banner("Event roster assigns anonymous aliases (S01, S02, ...) stored encrypted in Vault v2.", "info")
        lay.addWidget(self.banner)

        cols = QHBoxLayout()
        left = Card()
        left.body_layout.addWidget(SectionHeader("Vault Profiles"))
        self.list_vault = QListWidget()
        left.body_layout.addWidget(self.list_vault, 1)
        self.btn_add_samples = SecondaryButton("Add samples...")
        self.btn_add_samples.setToolTip("Add new voice samples to the selected person (no TOTP or quarantine delay).")
        self.btn_add_samples.clicked.connect(self._on_add_samples_clicked)
        left.body_layout.addWidget(self.btn_add_samples)
        cols.addWidget(left, 1)

        mid = QVBoxLayout()
        mid.addStretch(1)
        self.role_combo = QComboBox()
        self.role_combo.addItems(self.controller.ALLOWED_ROLES)
        mid.addWidget(self.role_combo)
        self.btn_add = PrimaryButton("Add →")
        self.btn_add.clicked.connect(self._on_add)
        self.btn_remove = SecondaryButton("← Remove")
        self.btn_remove.clicked.connect(self._on_remove)
        mid.addWidget(self.btn_add)
        mid.addWidget(self.btn_remove)
        mid.addStretch(1)
        cols.addLayout(mid)

        right = Card()
        right.body_layout.addWidget(SectionHeader("Event Roster"))
        self.list_roster = QListWidget()
        right.body_layout.addWidget(self.list_roster, 1)
        cols.addWidget(right, 1)
        lay.addLayout(cols, 1)

        footer = QHBoxLayout()
        self.btn_session_cfg = SecondaryButton("Session Config (Solo/Panel)…")
        self.btn_session_cfg.clicked.connect(self._on_open_session_cfg)
        footer.addWidget(self.btn_session_cfg)
        footer.addStretch(1)
        self.btn_cancel = SecondaryButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_save = PrimaryButton("Save Event Roster")
        self.btn_save.clicked.connect(self._on_save)
        footer.addWidget(self.btn_cancel)
        footer.addWidget(self.btn_save)
        lay.addLayout(footer)

        self.load_async()

    def _on_open_session_cfg(self) -> None:
        sess = SessionInfo(session_id=1, speaker_name="S01", clips=[])
        SessionConfigDialog(self.controller, sess, self.event_roster, parent=self).exec()

    def load_async(self) -> AsyncTask:
        task = AsyncTask(self.controller.worker_load_event_roster, self.event_id, token=CancellationToken())
        task.signals.result.connect(self._on_loaded)
        task.signals.error.connect(self._on_error)
        self._active_task = task
        self._pool.start(task)
        return task

    def _on_error(self, message: str, _tb: str = "") -> None:
        self.banner.set_message(f"Roster operation failed: {message}", "error")

    def _on_loaded(self, data: Dict[str, Any]) -> None:
        if not data.get("unlocked"):
            self.banner.set_message("Unlock the Voice Vault to view or edit event roster names.", "warn")
            self.btn_add.setEnabled(False)
            self.btn_save.setEnabled(False)
            return
        self.available_people = data.get("available") or []
        self.event_roster = data.get("roster") or []
        self._refresh_lists()

    def _refresh_lists(self) -> None:
        self.list_vault.clear()
        for p in self.available_people:
            label = p.get("display_name") or p.get("full_name") or p.get("name", "?")
            self.list_vault.addItem(f"{label} ({p.get('spk_id', '')})")
        self.list_roster.clear()
        for r in self.event_roster:
            self.list_roster.addItem(f"{r.get('alias', '?')} — {r.get('name', '?')} [{r.get('role', 'Speaker')}]")

    def _on_add_samples_clicked(self) -> None:
        row = self.list_vault.currentRow()
        if row < 0 or row >= len(self.available_people):
            self.banner.set_message("Select a person in Vault Profiles first.", "warn")
            return
        spk_id = self.available_people[row].get("spk_id", "")
        if not spk_id:
            return
        if self._on_add_samples_cb is not None:
            self._on_add_samples_cb(spk_id)
            self.load_async()

    def _on_add(self) -> None:
        row = self.list_vault.currentRow()
        if row < 0 or row >= len(self.available_people):
            return
        person = self.available_people[row]
        spk_id = person.get("spk_id", "")
        if any(r.get("spk_id") == spk_id for r in self.event_roster):
            return
        alias = self.controller.next_alias(self.event_roster)
        self.event_roster.append({
            "alias": alias,
            "spk_id": spk_id,
            "name": person.get("display_name") or person.get("full_name") or person.get("name", ""),
            "role": self.role_combo.currentText(),
        })
        self._refresh_lists()

    def _on_remove(self) -> None:
        row = self.list_roster.currentRow()
        if 0 <= row < len(self.event_roster):
            self.event_roster.pop(row)
            self._refresh_lists()

    def _on_save(self) -> None:
        task = AsyncTask(
            self.controller.worker_save_event_roster,
            self.event_id,
            self.event_roster,
            token=CancellationToken(),
        )
        task.signals.result.connect(lambda res: (setattr(self, "saved", res[0]), self.accept() if res[0] else self.banner.set_message(res[1], "error")))
        task.signals.error.connect(self._on_error)
        self._active_task = task
        self._pool.start(task)


class GlobalRosterDialog(QDialog):
    """Per-session speaker roster dialog (Qt parity for gui/roster_dialog.py)."""

    def __init__(self, controller: RosterController, members: Optional[List[Dict[str, str]]] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.members: List[Dict[str, str]] = list(members or [])
        self.setWindowTitle("Session Speaker Roster")
        self.setMinimumSize(500, 380)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(SPACE["lg"], SPACE["lg"], SPACE["lg"], SPACE["lg"])
        lay.setSpacing(SPACE["sm"])
        lay.addWidget(SectionHeader("Session Speakers", "Assign roles per session (one person can hold different roles across sessions)."))

        add_row = QHBoxLayout()
        self.name_field = TextField("Speaker Name", "Name")
        self.role_combo = QComboBox()
        self.role_combo.addItems(self.controller.ALLOWED_ROLES)
        self.btn_add = PrimaryButton("Add")
        self.btn_add.clicked.connect(self._on_add)
        add_row.addWidget(self.name_field, 2)
        add_row.addWidget(self.role_combo, 1)
        add_row.addWidget(self.btn_add)
        lay.addLayout(add_row)

        self.list_widget = QListWidget()
        lay.addWidget(self.list_widget, 1)
        self._refresh()

        footer = QHBoxLayout()
        self.btn_remove = SecondaryButton("Remove Selected")
        self.btn_remove.clicked.connect(self._on_remove)
        footer.addWidget(self.btn_remove)
        footer.addStretch(1)
        btn_cancel = SecondaryButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_save = PrimaryButton("Save Roster")
        btn_save.clicked.connect(self.accept)
        footer.addWidget(btn_cancel)
        footer.addWidget(btn_save)
        lay.addLayout(footer)

    def _refresh(self) -> None:
        self.list_widget.clear()
        for m in self.members:
            self.list_widget.addItem(f"{m['name']}  [{m['role']}]")

    def _on_add(self) -> None:
        name = self.name_field.text().strip()
        if not name:
            self.name_field.set_error("Enter a name.")
            return
        self.name_field.set_error("")
        mem = self.controller.build_roster_member(name, self.role_combo.currentText())
        self.members.append({"name": mem.name, "role": mem.role})
        self.name_field.setText("")
        self._refresh()

    def _on_remove(self) -> None:
        row = self.list_widget.currentRow()
        if 0 <= row < len(self.members):
            self.members.pop(row)
            self._refresh()


class SessionConfigDialog(QDialog):
    """Configure a session as Solo or Panel using event-roster aliases."""

    def __init__(
        self,
        controller: RosterController,
        session: SessionInfo,
        event_roster: List[Dict[str, Any]],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.session = session
        self.event_roster = list(event_roster)
        self.setWindowTitle(f"Configure Session {session.session_id}")
        self.setMinimumSize(500, 400)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(SPACE["lg"], SPACE["lg"], SPACE["lg"], SPACE["lg"])
        lay.setSpacing(SPACE["sm"])
        lay.addWidget(SectionHeader(f"Session {session.session_id} Structure", "Select Solo or Panel using event-roster aliases."))

        init_type = "panel" if session.session_type == "panel" else "solo"
        self.type_seg = SegmentedControl([("Solo Presentation", "solo"), ("Panel Discussion", "panel")], initial=init_type)
        self.type_seg.value_changed.connect(self._sync_mode)
        lay.addWidget(self.type_seg)

        aliases = [r.get("alias", "") for r in self.event_roster if r.get("alias")]
        self.solo_box = QComboBox()
        self.solo_box.addItems(aliases or ["(no roster aliases)"])
        self.host_box = QComboBox()
        self.host_box.addItems(aliases or ["(no roster aliases)"])

        self.solo_wrap = Card()
        self.solo_wrap.body_layout.addWidget(QLabel("Expected Speaker Alias:"))
        self.solo_wrap.body_layout.addWidget(self.solo_box)
        lay.addWidget(self.solo_wrap)

        self.panel_wrap = Card()
        self.panel_wrap.body_layout.addWidget(QLabel("Host Alias:"))
        self.panel_wrap.body_layout.addWidget(self.host_box)
        self.panel_wrap.body_layout.addWidget(QLabel("Panelists:"))
        self.panelist_checks: Dict[str, QCheckBox] = {}
        for r in self.event_roster:
            alias = r.get("alias", "")
            cb = QCheckBox(f"{alias} — {r.get('name', '')}")
            self.panelist_checks[alias] = cb
            self.panel_wrap.body_layout.addWidget(cb)
        lay.addWidget(self.panel_wrap)

        lay.addStretch(1)
        footer = QHBoxLayout()
        footer.addStretch(1)
        btn_cancel = SecondaryButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_apply = PrimaryButton("Apply Configuration")
        btn_apply.clicked.connect(self._on_apply)
        footer.addWidget(btn_cancel)
        footer.addWidget(btn_apply)
        lay.addLayout(footer)
        self._sync_mode(init_type)

    def _sync_mode(self, mode: str) -> None:
        self.solo_wrap.setVisible(mode == "solo")
        self.panel_wrap.setVisible(mode == "panel")

    def _on_apply(self) -> None:
        mode = self.type_seg.value()
        panelists = [a for a, cb in self.panelist_checks.items() if cb.isChecked()]
        self.controller.apply_session_config(
            self.session,
            mode,
            self.solo_box.currentText() if self.event_roster else "",
            self.host_box.currentText() if self.event_roster else "",
            panelists,
        )
        self.accept()
