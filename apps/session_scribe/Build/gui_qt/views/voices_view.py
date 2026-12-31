"""
gui_qt/views/voices_view.py

Phase VT — Dedicated "Voices" tab (right after APIs, before Stage 2).
Vault-gated identically to APIs:
  - While locked: shows ONLY EmptyState + "Unlock vault" button.
  - On lock (manual, auto-lock, screen lock): immediately clears every row,
    sample detail, and pending consent edit.
  - Unlocked: search/filter, sorting, people list (name shown ONLY locally,
    never logged), sample details table, editable per-person consent with
    explicit Save / Cancel, Add samples, protected Quarantine/Delete (TOTP),
    Enroll new person, Global Roster, Event Roster (pick scanned event),
    Quarantine Manager, TOTP Setup, and Change Passphrase.
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable, List, Optional, Tuple

from PySide6.QtCore import QThreadPool, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..controllers.voices_controller import PersonRow, SampleDetail, VoicesController
from ..theme.tokens import SPACE
from ..workers.async_task import AsyncTask, CancellationToken
from .components import (
    Badge,
    Banner,
    Card,
    DangerButton,
    EmptyState,
    PrimaryButton,
    SecondaryButton,
    SectionHeader,
)


class VoicesView(QWidget):
    """Vault-gated voice profile, sample, roster, and security management tab."""

    def __init__(
        self,
        controller: VoicesController,
        on_unlock_requested: Optional[Callable[[], None]] = None,
        on_enroll_requested: Optional[Callable[[Optional[str]], None]] = None,
        on_global_roster_requested: Optional[Callable[[], None]] = None,
        on_event_roster_requested: Optional[Callable[[str], None]] = None,
        on_quarantine_requested: Optional[Callable[[], None]] = None,
        on_quarantine_person_requested: Optional[Callable[[str], None]] = None,
        on_totp_requested: Optional[Callable[[], None]] = None,
        on_change_passphrase_requested: Optional[Callable[[], None]] = None,
        theme_mode: str = "light",
        event_context=None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._on_unlock = on_unlock_requested
        self._on_enroll = on_enroll_requested
        self._on_global_roster = on_global_roster_requested
        self._on_event_roster = on_event_roster_requested
        self._on_quarantine_mgr = on_quarantine_requested
        self._on_quarantine_person = on_quarantine_person_requested
        self._on_totp = on_totp_requested
        self._on_change_pw = on_change_passphrase_requested
        self._theme_mode = theme_mode
        self.event_context = event_context
        self._pool = QThreadPool.globalInstance()
        self._tasks: List[AsyncTask] = []

        self._all_people: List[PersonRow] = []
        self._visible_people: List[PersonRow] = []
        self._selected_person: Optional[PersonRow] = None
        self._consent_dirty = False
        self._consent_saving = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        # Locked state page
        self._locked_wrap = QWidget()
        self._locked_wrap.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._locked_wrap.setAutoFillBackground(True)
        lk_lay = QVBoxLayout(self._locked_wrap)
        lk_lay.setContentsMargins(SPACE["lg"], SPACE["lg"], SPACE["lg"], SPACE["lg"])
        self.locked_empty = EmptyState(
            title="Vault is locked",
            description="Enrolled voice profiles, reference samples, and consent records are protected inside your Voice Vault.",
            theme_mode=self._theme_mode,
        )
        lk_lay.addWidget(self.locked_empty, 1)
        self.btn_unlock = PrimaryButton("Unlock vault")
        self.btn_unlock.clicked.connect(self._handle_unlock_click)
        lk_row = QHBoxLayout()
        lk_row.addStretch(1)
        lk_row.addWidget(self.btn_unlock)
        lk_row.addStretch(1)
        lk_lay.addLayout(lk_row)
        lk_lay.addStretch(1)
        root.addWidget(self._locked_wrap)

        # Unlocked state page
        self._unlocked_wrap = QWidget()
        u_lay = QVBoxLayout(self._unlocked_wrap)
        u_lay.setContentsMargins(SPACE["lg"], SPACE["md"], SPACE["lg"], SPACE["md"])
        u_lay.setSpacing(SPACE["sm"])
        root.addWidget(self._unlocked_wrap)

        self._build_unlocked_ui(u_lay)
        self.refresh_lock_state()

    def _build_unlocked_ui(self, lay: QVBoxLayout) -> None:
        hdr = Card(padding=SPACE["md"])
        hdr.body_layout.addWidget(
            SectionHeader(
                "Voices & Rosters",
                "Speaker names are displayed strictly in this local window — never logged and never sent to any cloud service.",
            )
        )
        # Action toolbar
        bar = QHBoxLayout()
        self.btn_enroll = PrimaryButton("Enroll New Person")
        self.btn_enroll.clicked.connect(lambda: self._on_enroll(None) if self._on_enroll else None)
        self.btn_global_roster = SecondaryButton("Global Roster")
        self.btn_global_roster.clicked.connect(lambda: self._on_global_roster() if self._on_global_roster else None)
        self.btn_event_roster = SecondaryButton("Event Roster…")
        self.btn_event_roster.clicked.connect(self._handle_event_roster_click)
        self.btn_quarantine_mgr = SecondaryButton("Quarantine Manager")
        self.btn_quarantine_mgr.clicked.connect(lambda: self._on_quarantine_mgr() if self._on_quarantine_mgr else None)
        self.btn_totp = SecondaryButton("TOTP Setup")
        self.btn_totp.clicked.connect(lambda: self._on_totp() if self._on_totp else None)
        self.btn_change_pw = SecondaryButton("Change Passphrase")
        self.btn_change_pw.clicked.connect(lambda: self._on_change_pw() if self._on_change_pw else None)
        for b in (
            self.btn_enroll,
            self.btn_global_roster,
            self.btn_event_roster,
            self.btn_quarantine_mgr,
            self.btn_totp,
            self.btn_change_pw,
        ):
            bar.addWidget(b)
        bar.addStretch(1)
        hdr.body_layout.addLayout(bar)

        # Search + Sort row
        frow = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Filter by name, status, or consent...")
        self.search_edit.textChanged.connect(self._apply_filter_sort)
        self.sort_combo = QComboBox()
        self.sort_combo.addItem("Sort: Name", "name")
        self.sort_combo.addItem("Sort: Samples", "samples")
        self.sort_combo.addItem("Sort: Last sample", "last_sample")
        self.sort_combo.addItem("Sort: Status", "status")
        self.sort_combo.currentIndexChanged.connect(self._apply_filter_sort)
        self.btn_refresh = SecondaryButton("Refresh")
        self.btn_refresh.clicked.connect(self.load_people_async)
        frow.addWidget(self.search_edit, 1)
        frow.addWidget(self.sort_combo)
        frow.addWidget(self.btn_refresh)
        hdr.body_layout.addLayout(frow)
        lay.addWidget(hdr)

        self.banner = Banner("Select a profile to inspect samples or update consent.", "info")
        self.banner.setMinimumHeight(40)
        lay.addWidget(self.banner)

        # Empty state when 0 profiles exist
        self.empty_people_wrap = QWidget()
        ep_lay = QVBoxLayout(self.empty_people_wrap)
        self.empty_people = EmptyState(
            title="No voices enrolled yet",
            description="Enroll your first voice profile with 3–5 clean samples (automatic best-sample selection included).",
            theme_mode=self._theme_mode,
        )
        ep_lay.addWidget(self.empty_people)
        ep_btn_row = QHBoxLayout()
        ep_btn_row.addStretch(1)
        self.btn_enroll_first = PrimaryButton("Enroll your first voice")
        self.btn_enroll_first.clicked.connect(lambda: self._on_enroll(None) if self._on_enroll else None)
        ep_btn_row.addWidget(self.btn_enroll_first)
        ep_btn_row.addStretch(1)
        ep_lay.addLayout(ep_btn_row)
        lay.addWidget(self.empty_people_wrap, 1)

        # Main splitter: People list | Detail panel
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.people_table = QTableWidget(0, 5)
        self.people_table.setHorizontalHeaderLabels(["Name", "Samples", "Last sample", "Status", "Consent"])
        self.people_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.people_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.people_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.people_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.people_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.people_table.verticalHeader().setVisible(False)
        self.people_table.itemSelectionChanged.connect(self._on_person_selected)
        self.splitter.addWidget(self.people_table)

        # Detail panel
        detail_scroll = QScrollArea()
        detail_scroll.setWidgetResizable(True)
        detail_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        detail_body = QWidget()
        d_lay = QVBoxLayout(detail_body)
        d_lay.setContentsMargins(SPACE["sm"], 0, 0, 0)
        d_lay.setSpacing(SPACE["sm"])
        detail_scroll.setWidget(detail_body)

        self.detail_card = Card(padding=SPACE["md"])
        self.detail_name = QLabel("No person selected")
        self.detail_name.setProperty("ssRole", "sectionTitle")
        self.detail_status_badge = Badge("—", "neutral")
        d_top = QHBoxLayout()
        d_top.addWidget(self.detail_name, 1)
        d_top.addWidget(self.detail_status_badge)
        self.detail_card.body_layout.addLayout(d_top)

        d_acts = QHBoxLayout()
        self.btn_add_samples = PrimaryButton("Add samples…")
        self.btn_add_samples.setToolTip("Add new samples without TOTP (soft limit 10, warnings on different speaker / duplicate).")
        self.btn_add_samples.setEnabled(False)
        self.btn_add_samples.clicked.connect(self._handle_add_samples)
        self.btn_quarantine_person = DangerButton("Quarantine / Delete (TOTP)…")
        self.btn_quarantine_person.setToolTip("Protected action — requires passphrase + TOTP and 24-hour quarantine hold.")
        self.btn_quarantine_person.setEnabled(False)
        self.btn_quarantine_person.clicked.connect(self._handle_quarantine_person)
        d_acts.addWidget(self.btn_add_samples)
        d_acts.addWidget(self.btn_quarantine_person)
        d_acts.addStretch(1)
        self.detail_card.body_layout.addLayout(d_acts)
        d_lay.addWidget(self.detail_card)

        # Editable per-person consent card (Save / Cancel, no TOTP)
        consent_card = Card(padding=SPACE["md"])
        chdr = QHBoxLayout()
        chdr.addWidget(SectionHeader("Per-Person Consent", "Editable without TOTP. Stored encrypted in Vault v2 Zone 1."))
        self.consent_badge = Badge("", "warn")
        self.consent_badge.hide()
        chdr.addWidget(self.consent_badge)
        consent_card.body_layout.addLayout(chdr)

        self.consent_cb = QCheckBox("Confirmed consent recorded")
        self.consent_cb.toggled.connect(lambda _c: self._update_consent_dirty())
        consent_card.body_layout.addWidget(self.consent_cb)

        crow = QHBoxLayout()
        self.consent_date = QLineEdit()
        self.consent_date.setPlaceholderText("YYYY-MM-DD")
        self.consent_date.textChanged.connect(lambda _t: self._update_consent_dirty())
        self.consent_note = QLineEdit()
        self.consent_note.setPlaceholderText("Short consent note (optional)")
        self.consent_note.textChanged.connect(lambda _t: self._update_consent_dirty())
        crow.addWidget(QLabel("Date:"))
        crow.addWidget(self.consent_date)
        crow.addWidget(QLabel("Note:"))
        crow.addWidget(self.consent_note, 1)
        consent_card.body_layout.addLayout(crow)

        cbtns = QHBoxLayout()
        cbtns.addStretch(1)
        self.btn_consent_cancel = SecondaryButton("Cancel")
        self.btn_consent_cancel.setEnabled(False)
        self.btn_consent_cancel.clicked.connect(self._on_consent_cancel)
        self.btn_consent_save = PrimaryButton("Save")
        self.btn_consent_save.setEnabled(False)
        self.btn_consent_save.clicked.connect(self._on_consent_save)
        cbtns.addWidget(self.btn_consent_cancel)
        cbtns.addWidget(self.btn_consent_save)
        consent_card.body_layout.addLayout(cbtns)
        d_lay.addWidget(consent_card)

        # Read-only sample details table
        samp_card = Card(padding=SPACE["md"])
        samp_card.body_layout.addWidget(SectionHeader("Sample Details (Read-Only)", "Date added, source file, time range, quality class, SNR, event, and note."))
        self.samples_table = QTableWidget(0, 8)
        self.samples_table.setHorizontalHeaderLabels(["Sample", "Date", "Source file", "Range", "Quality", "SNR", "Event", "Note"])
        self.samples_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.samples_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.samples_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.samples_table.setMinimumHeight(180)
        samp_card.body_layout.addWidget(self.samples_table)
        d_lay.addWidget(samp_card, 1)

        self.splitter.addWidget(detail_scroll)
        self.splitter.setSizes([460, 560])
        lay.addWidget(self.splitter, 1)

    def apply_theme(self, mode: str) -> None:
        self._theme_mode = mode
        self.locked_empty.apply_theme(mode)
        self.empty_people.apply_theme(mode)

    def _handle_unlock_click(self) -> None:
        if self._on_unlock:
            self._on_unlock()
        self.refresh_lock_state()

    def refresh_lock_state(self) -> None:
        if not self.controller.is_vault_unlocked():
            self._clear_all_state()
            self._locked_wrap.show()
            self._unlocked_wrap.hide()
            return
        self._locked_wrap.hide()
        self._unlocked_wrap.show()
        self.load_people_async()

    def _clear_all_state(self) -> None:
        self._all_people.clear()
        self._visible_people.clear()
        self._selected_person = None
        self._consent_dirty = False
        self.people_table.setRowCount(0)
        self.samples_table.setRowCount(0)
        self.detail_name.setText("No person selected")
        self.detail_status_badge.setText("—")
        self.consent_cb.blockSignals(True); self.consent_cb.setChecked(False); self.consent_cb.blockSignals(False)
        self.consent_date.blockSignals(True); self.consent_date.clear(); self.consent_date.blockSignals(False)
        self.consent_note.blockSignals(True); self.consent_note.clear(); self.consent_note.blockSignals(False)
        self.btn_add_samples.setEnabled(False)
        self.btn_quarantine_person.setEnabled(False)
        self.btn_consent_save.setEnabled(False)
        self.btn_consent_cancel.setEnabled(False)
        self.consent_badge.hide()

    def load_people_async(self) -> Optional[AsyncTask]:
        if not self.controller.is_vault_unlocked():
            return None
        task = AsyncTask(self.controller.worker_load_people, token=CancellationToken())
        task.signals.result.connect(self._on_people_loaded)
        task.signals.error.connect(lambda msg: self.banner.set_message(msg, "error"))
        self._tasks.append(task)
        self._pool.start(task)
        return task

    def _on_people_loaded(self, rows: List[PersonRow]) -> None:
        self._all_people = rows
        has_any = bool(rows)
        self.empty_people_wrap.setVisible(not has_any)
        self.splitter.setVisible(has_any)
        self._apply_filter_sort()

    def _apply_filter_sort(self) -> None:
        sort_key = str(self.sort_combo.currentData() or "name")
        self._visible_people = self.controller.filter_and_sort_people(
            self._all_people,
            query=self.search_edit.text(),
            sort_by=sort_key,
        )
        self.people_table.setRowCount(len(self._visible_people))
        for r_idx, p in enumerate(self._visible_people):
            self.people_table.setItem(r_idx, 0, QTableWidgetItem(p.display_name))
            self.people_table.setItem(r_idx, 1, QTableWidgetItem(str(p.sample_count)))
            self.people_table.setItem(r_idx, 2, QTableWidgetItem(p.last_sample_date or "—"))
            st_item = QTableWidgetItem(p.status)
            if p.is_quarantined:
                st_item.setForeground(Qt.GlobalColor.darkYellow)
            self.people_table.setItem(r_idx, 3, st_item)
            self.people_table.setItem(r_idx, 4, QTableWidgetItem(p.consent_label))

    def _on_person_selected(self) -> None:
        row = self.people_table.currentRow()
        if row < 0 or row >= len(self._visible_people):
            return
        person = self._visible_people[row]
        self._selected_person = person
        self.detail_name.setText(person.display_name)
        self.detail_status_badge.setText(person.status)
        self.detail_status_badge.set_kind("warn" if person.is_quarantined else "success")
        self.btn_add_samples.setEnabled(not person.is_quarantined)
        self.btn_quarantine_person.setEnabled(True)
        self._load_consent_fields(person)
        self._load_samples_async(person.spk_id)

    def _load_consent_fields(self, person: PersonRow) -> None:
        self.consent_cb.blockSignals(True)
        self.consent_date.blockSignals(True)
        self.consent_note.blockSignals(True)
        self.consent_cb.setChecked(person.consent_confirmed)
        self.consent_date.setText(person.consent_date)
        self.consent_note.setText(person.consent_note)
        self.consent_cb.blockSignals(False)
        self.consent_date.blockSignals(False)
        self.consent_note.blockSignals(False)
        self._update_consent_dirty()

    def _update_consent_dirty(self) -> None:
        if self._selected_person is None or self._consent_saving:
            self.btn_consent_save.setEnabled(False)
            self.btn_consent_cancel.setEnabled(False)
            self.consent_badge.hide()
            return
        dirty = self.controller.is_consent_dirty(
            self._selected_person,
            self.consent_cb.isChecked(),
            self.consent_date.text(),
            self.consent_note.text(),
        )
        self._consent_dirty = dirty
        self.btn_consent_save.setEnabled(dirty)
        self.btn_consent_cancel.setEnabled(dirty)
        if dirty:
            self.consent_badge.setText("Unsaved changes")
            self.consent_badge.set_kind("warn")
            self.consent_badge.show()
        else:
            self.consent_badge.hide()

    def _on_consent_cancel(self) -> None:
        if self._selected_person is not None:
            self._load_consent_fields(self._selected_person)
            self.banner.set_message("Discarded unsaved consent edits.", "info")

    def _on_consent_save(self) -> Optional[AsyncTask]:
        if self._selected_person is None or not self._consent_dirty or self._consent_saving:
            return None
        p = self._selected_person
        conf = self.consent_cb.isChecked()
        d_str = self.consent_date.text().strip() or (datetime.now().strftime("%Y-%m-%d") if conf else "")
        n_str = self.consent_note.text().strip()
        self._consent_saving = True
        self.btn_consent_save.setEnabled(False)
        self.btn_consent_save.setText("Saving...")
        task = AsyncTask(self.controller.worker_save_consent, p.spk_id, conf, d_str, n_str, token=CancellationToken())
        task.signals.result.connect(lambda res, sid=p.spk_id, co=conf, ds=d_str, ns=n_str: self._on_consent_saved(res, sid, co, ds, ns))
        task.signals.error.connect(lambda msg: (setattr(self, "_consent_saving", False), self.btn_consent_save.setText("Save"), self.banner.set_message(msg, "error")))
        self._tasks.append(task)
        self._pool.start(task)
        return task

    def _on_consent_saved(self, res, spk_id: str, conf: bool, d_str: str, n_str: str) -> None:
        self._consent_saving = False
        self.btn_consent_save.setText("Save")
        ok, msg = res
        if not ok:
            self.banner.set_message(msg, "error")
            self._update_consent_dirty()
            return
        if self._selected_person is not None and self._selected_person.spk_id == spk_id:
            self._selected_person.consent_confirmed = conf
            self._selected_person.consent_date = d_str
            self._selected_person.consent_note = n_str
        self._consent_dirty = False
        self.btn_consent_save.setEnabled(False)
        self.btn_consent_cancel.setEnabled(False)
        self.consent_badge.hide()
        self._apply_filter_sort()
        self.banner.set_message(msg, "success")

    def _load_samples_async(self, spk_id: str) -> None:
        task = AsyncTask(self.controller.worker_load_person_samples, spk_id, token=CancellationToken())
        task.signals.result.connect(self._populate_samples)
        self._tasks.append(task)
        self._pool.start(task)

    def _populate_samples(self, samples: List[SampleDetail]) -> None:
        self.samples_table.setRowCount(len(samples))
        for r_idx, s in enumerate(samples):
            for c_idx, val in enumerate((s.name, s.date_added, s.source_file, s.time_range, s.quality_class, s.snr_db, s.event_name, s.note)):
                self.samples_table.setItem(r_idx, c_idx, QTableWidgetItem(val))

    def _handle_add_samples(self) -> None:
        if self._selected_person and self._on_enroll:
            self._on_enroll(self._selected_person.spk_id)
            self.load_people_async()

    def _handle_quarantine_person(self) -> None:
        if self._selected_person and self._on_quarantine_person:
            self._on_quarantine_person(self._selected_person.spk_id)
            self.load_people_async()

    def _handle_event_roster_click(self) -> None:
        task = AsyncTask(self.controller.worker_scan_events, token=CancellationToken())
        task.signals.result.connect(self._pick_event_for_roster)
        self._tasks.append(task)
        self._pool.start(task)

    def _pick_event_for_roster(self, events: List[Tuple[str, str]]) -> None:
        if not events:
            if self._on_event_roster:
                self._on_event_roster("")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Select Event for Roster")
        lay = QVBoxLayout(dlg)
        lay.addWidget(SectionHeader("Choose an Event", "Select an event with a saved manifest to open its Event Roster."))
        combo = QComboBox()
        cur_name = ""
        if self.event_context is not None:
            cur_name = (self.event_context.current_event_name or "").strip().lower()
        sel_idx = 0
        for idx_ev, (name, eid) in enumerate(events):
            combo.addItem(name, eid)
            if cur_name and name.strip().lower() == cur_name:
                sel_idx = idx_ev
        if events:
            combo.setCurrentIndex(sel_idx)
        lay.addWidget(combo)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lay.addWidget(btns)
        if dlg.exec() == QDialog.DialogCode.Accepted and self._on_event_roster:
            self._on_event_roster(str(combo.currentData() or ""))
