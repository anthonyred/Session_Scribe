"""
gui_qt/views/stage2_view.py

Phase Q2 Stage 2 View (widgets only — all logic & disk I/O delegated to Stage2Controller + AsyncTask).
Matches Tk Stage 2 parity:
  - Event details (Folder + Browse + Scan Events in D:\\Events, elided resolved paths banner w/ tooltips,
    Name, Date w/ reserved-height blur hint, Organiser, Venue, Sponsors, Speaker Mode One/Multiple)
  - Media separation (Dry-Run, Confirm & Move Files, Undo Last Separation, manifest identity banners)
  - Sessions & photos (Gap threshold, Photo grace margin, Detect Sessions, disabled Enroll Voice Profile
    with Q4 tooltip, Save Manifest NEVER blocked by manifest notice, Speaker Mapping paste box,
    QTableView + QAbstractTableModel for Sessions & Photos)
"""

from __future__ import annotations

import os
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QThreadPool, Qt, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QPlainTextEdit,
    QRadioButton,
    QScrollArea,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from scribe_core.manifest import EventDetails
from scribe_core.media_separator import SeparationPreview
from scribe_core.session_grouper import ClipInfo, PhotoInfo, SessionInfo

from ..controllers.event_context import EventContext
from ..controllers.stage2_controller import (
    Stage2Controller,
    can_move_files,
    can_save_manifest,
    optional_warnings,
    required_fields_ready,
    validate_date_hint,
)
from ..theme.tokens import SPACE
from ..workers.async_task import AsyncTask, CancellationToken
from .components import (
    Banner,
    Card,
    DangerButton,
    PrimaryButton,
    ProgressBar,
    SecondaryButton,
    SectionHeader,
    SegmentedControl,
    TextField,
)
from .stage2_models import PhotosTableModel, SessionsTableModel


class _ElidedPathLabel(QLabel):
    """Elides long paths cleanly with the full path in the tooltip."""

    def __init__(self, prefix: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._prefix = prefix
        self._full_text = ""
        self.setProperty("ssRole", "code")

    def set_path(self, path: str) -> None:
        self._full_text = path
        self.setToolTip(path)
        self._refresh()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh()

    def _refresh(self) -> None:
        avail = max(120, self.width() - 8)
        fm = QFontMetrics(self.font())
        elided = fm.elidedText(self._full_text, Qt.TextElideMode.ElideMiddle, avail) if self._full_text else "—"
        self.setText(f"{self._prefix}{elided}")


class Stage2View(QWidget):
    """Stage 2 Qt frontend with zero blocking I/O on the UI thread."""

    status_message = Signal(str)

    def __init__(
        self,
        controller: Optional[Stage2Controller] = None,
        toast_cb: Optional[Callable[[str], None]] = None,
        on_enroll_requested: Optional[Callable[[], None]] = None,
        event_context: Optional[EventContext] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller or Stage2Controller()
        self._toast_cb = toast_cb or (lambda _m: None)
        self._on_enroll_requested = on_enroll_requested
        self.event_context = event_context
        self._suppress_ctx_sync = False
        self._pool = QThreadPool.globalInstance()
        self._active_task: Optional[AsyncTask] = None

        # In-memory state (populated by worker signals)
        self.sessions: List[SessionInfo] = []
        self.clips: List[ClipInfo] = []
        self.photos: List[PhotoInfo] = []
        self.unassigned_photos: List[PhotoInfo] = []
        self.current_preview: Optional[SeparationPreview] = None
        self.event_id: str = ""
        self.manifest_uuid: str = ""
        self._manifest_unresolved: bool = False
        self._conflict_info: Optional[Dict] = None
        self._data_exists: bool = False
        self._has_videos: bool = False

        self._build_ui()
        self._refresh_button_states()
        if self.event_context is not None:
            self.event_context.add_listener(self._on_context_event_changed)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)

        content = QWidget()
        scroll.setWidget(content)
        lay = QVBoxLayout(content)
        lay.setContentsMargins(SPACE["lg"], SPACE["lg"], SPACE["lg"], SPACE["lg"])
        lay.setSpacing(SPACE["md"])

        # ── Card 1: Event Details ──────────────────────────────────────
        c_event = Card()
        c_event.body_layout.addWidget(SectionHeader("Event details", "Select the event root folder and complete metadata."))

        self.provider_readonly_label = QLabel("Transcription provider: Local Whisper (change in the APIs tab)")
        self.provider_readonly_label.setProperty("ssRole", "hint")
        c_event.body_layout.addWidget(self.provider_readonly_label)

        folder_row = QHBoxLayout()
        folder_row.setSpacing(SPACE["sm"])
        self.folder_field = TextField("Event Folder", r"D:\Events\<event>  (event root only)", hint="Full paths appear below.")
        self.folder_field.edit.editingFinished.connect(self._on_folder_edited)
        folder_row.addWidget(self.folder_field, 1)

        btn_col = QVBoxLayout()
        btn_col.addSpacing(20)
        brow_row = QHBoxLayout()
        brow_row.setSpacing(SPACE["xs"])
        self.btn_browse = SecondaryButton("Browse...")
        self.btn_browse.clicked.connect(self._on_browse)
        self.btn_scan = SecondaryButton("Scan Events in D:\\Events")
        self.btn_scan.clicked.connect(self._on_scan_events)
        brow_row.addWidget(self.btn_browse)
        brow_row.addWidget(self.btn_scan)
        btn_col.addLayout(brow_row)
        btn_col.addStretch(1)
        folder_row.addLayout(btn_col)
        c_event.body_layout.addLayout(folder_row)

        # Resolved paths panel (elided with full text tooltip)
        self.paths_card = Card(padding=SPACE["sm"])
        self.lbl_path_root = _ElidedPathLabel("root:     ")
        self.lbl_path_data = _ElidedPathLabel("data:     ")
        self.lbl_path_scribe = _ElidedPathLabel("scribe:   ")
        self.lbl_path_manifest = _ElidedPathLabel("manifest: ")
        for lbl in (self.lbl_path_root, self.lbl_path_data, self.lbl_path_scribe, self.lbl_path_manifest):
            self.paths_card.body_layout.addWidget(lbl)
        c_event.body_layout.addWidget(self.paths_card)

        # Tidy two-column form
        grid = QGridLayout()
        grid.setHorizontalSpacing(SPACE["lg"])
        grid.setVerticalSpacing(SPACE["xs"])
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        self.name_field = TextField("Event Name", "Event name")
        self.date_field = TextField("Date", "e.g. 21 November 2026", hint="")
        self.date_field.edit.editingFinished.connect(self._on_date_blur)
        self.organiser_field = TextField("Organiser", "Organiser (optional for now)")
        self.venue_field = TextField("Venue", "Venue (optional for now)")
        self.sponsors_field = TextField("Sponsors (opt)", "Sponsors (optional)")
        # Compact bottom row — no extra dead empty space under Sponsors
        self.sponsors_field.message_label.hide()

        mode_wrap = QWidget()
        mw_lay = QVBoxLayout(mode_wrap)
        mw_lay.setContentsMargins(0, 0, 0, 0)
        mw_lay.setSpacing(SPACE["xs"])
        ml = QLabel("Speaker Mode")
        ml.setProperty("ssRole", "fieldLabel")
        mw_lay.addWidget(ml)
        self.speaker_mode_seg = SegmentedControl(
            [("One speaker", "single"), ("Multiple speakers", "panel")],
            initial="single",
        )
        # Keep radio compatibility attributes for tests/controllers
        self.radio_single = self.speaker_mode_seg._buttons["single"]
        self.radio_panel = self.speaker_mode_seg._buttons["panel"]
        mw_lay.addWidget(self.speaker_mode_seg, 0, Qt.AlignmentFlag.AlignLeft)
        mw_lay.addStretch(1)

        grid.addWidget(self.name_field, 0, 0)
        grid.addWidget(self.date_field, 0, 1)
        grid.addWidget(self.organiser_field, 1, 0)
        grid.addWidget(self.venue_field, 1, 1)
        grid.addWidget(self.sponsors_field, 2, 0)
        grid.addWidget(mode_wrap, 2, 1)
        c_event.body_layout.addLayout(grid)

        self.warning_label = QLabel("")
        self.warning_label.setProperty("ssRole", "errorText")
        self.warning_label.setFixedHeight(16)  # Compact reserved slot — zero layout jumping
        c_event.body_layout.addWidget(self.warning_label)
        lay.addWidget(c_event)

        for field in (self.folder_field.edit, self.name_field.edit, self.date_field.edit, self.organiser_field.edit, self.venue_field.edit):
            field.textChanged.connect(self._on_form_changed)

        # ── Card 2: Media Separation ───────────────────────────────────
        c_media = Card()
        c_media.body_layout.addWidget(SectionHeader("Media separation", "Dry-run before moving files into Videos/ and Photos/."))

        self.status_banner = Banner("Ready. Select an event folder, enter Name and Date, then dry-run before moving.", "info")
        c_media.body_layout.addWidget(self.status_banner)

        # Reserved-height calm manifest recovery bar (zero button layout jump when appearing/disappearing)
        self.notice_bar = QWidget()
        self.notice_bar.setFixedHeight(40)
        nb_lay = QHBoxLayout(self.notice_bar)
        nb_lay.setContentsMargins(0, 0, 0, 0)
        nb_lay.setSpacing(SPACE["sm"])
        self.notice_label = QLabel("")
        self.notice_label.setWordWrap(True)
        nb_lay.addWidget(self.notice_label, 1)
        self.btn_relink = PrimaryButton("Re-link")
        self.btn_relink.clicked.connect(self._on_relink)
        self.btn_open_other = SecondaryButton("Open Other Event Folder")
        self.btn_open_other.clicked.connect(self._on_open_other_event)
        self.btn_start_new = SecondaryButton("Start New Manifest Here")
        self.btn_start_new.clicked.connect(self._on_start_new_manifest)
        nb_lay.addWidget(self.btn_relink)
        nb_lay.addWidget(self.btn_open_other)
        nb_lay.addWidget(self.btn_start_new)
        self.btn_relink.hide()
        self.btn_open_other.hide()
        self.btn_start_new.hide()
        c_media.body_layout.addWidget(self.notice_bar)

        self.progress_bar = ProgressBar("Idle")
        c_media.body_layout.addWidget(self.progress_bar)

        sep_btns = QHBoxLayout()
        sep_btns.setSpacing(SPACE["sm"])
        self.btn_dry_run = PrimaryButton("Dry-Run Media Separation")
        self.btn_dry_run.clicked.connect(self.run_dry_run)
        self.btn_confirm_move = SecondaryButton("Confirm & Move Files")
        self.btn_confirm_move.clicked.connect(self.run_confirm_move)
        self.btn_undo = SecondaryButton("Undo Last Separation")
        self.btn_undo.clicked.connect(self.run_undo)
        self.btn_cancel = DangerButton("Cancel")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self.cancel_active_task)
        sep_btns.addWidget(self.btn_dry_run)
        sep_btns.addWidget(self.btn_confirm_move)
        sep_btns.addWidget(self.btn_undo)
        sep_btns.addWidget(self.btn_cancel)
        sep_btns.addStretch(1)
        c_media.body_layout.addLayout(sep_btns)
        lay.addWidget(c_media)

        # ── Card 3: Sessions and Photos ────────────────────────────────
        c_sess = Card()
        c_sess.body_layout.addWidget(SectionHeader("Sessions and photos", "Group clips by speaker mapping and time gaps, assign photos, and save manifest.json."))

        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(SPACE["sm"])
        ctrl_row.addWidget(QLabel("Gap Threshold (min):"))
        self.gap_spin = QDoubleSpinBox()
        self.gap_spin.setRange(1.0, 120.0)
        self.gap_spin.setValue(10.0)
        self.gap_spin.setSingleStep(1.0)
        ctrl_row.addWidget(self.gap_spin)

        ctrl_row.addWidget(QLabel("Photo Grace Margin (min):"))
        self.grace_spin = QDoubleSpinBox()
        self.grace_spin.setRange(0.0, 60.0)
        self.grace_spin.setValue(3.0)
        self.grace_spin.setSingleStep(0.5)
        ctrl_row.addWidget(self.grace_spin)

        self.btn_detect = PrimaryButton("Detect Sessions & Assign Photos")
        self.btn_detect.clicked.connect(self.run_detect_sessions)
        self.btn_enroll = SecondaryButton("Enroll Voice Profile...")
        self.btn_enroll.setEnabled(True)
        self.btn_enroll.setToolTip("Enroll a speaker voice profile into Vault v2 (requires unlocked vault).")
        self.btn_enroll.clicked.connect(lambda: self._on_enroll_requested() if self._on_enroll_requested else None)
        self.btn_save = PrimaryButton("Save Manifest (manifest.json)")
        self.btn_save.clicked.connect(self.run_save_manifest)
        ctrl_row.addWidget(self.btn_detect)
        ctrl_row.addWidget(self.btn_enroll)
        ctrl_row.addStretch(1)
        ctrl_row.addWidget(self.btn_save)
        c_sess.body_layout.addLayout(ctrl_row)

        map_hint = QLabel(
            "Speaker Mapping (optional) — format: VID001.mp4, VID002.mp4 - Speaker Name  (continuation lines supported, .mp4 optional)"
        )
        map_hint.setProperty("ssRole", "hint")
        map_hint.setWordWrap(True)
        c_sess.body_layout.addWidget(map_hint)

        self.mapping_edit = QPlainTextEdit()
        self.mapping_edit.setMaximumHeight(92)
        self.mapping_edit.setPlaceholderText("VID001.mp4, VID002.mp4 - Speaker A\nVID003.mp4 - Speaker B")
        c_sess.body_layout.addWidget(self.mapping_edit)

        self.sessions_model = SessionsTableModel()
        self.sessions_table = QTableView()
        self.sessions_table.setModel(self.sessions_model)
        self.sessions_table.setAlternatingRowColors(True)
        self.sessions_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.sessions_table.setMinimumHeight(150)
        self.sessions_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        c_sess.body_layout.addWidget(self.sessions_table)

        self.photos_model = PhotosTableModel()
        self.photos_table = QTableView()
        self.photos_table.setModel(self.photos_model)
        self.photos_table.setAlternatingRowColors(True)
        self.photos_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.photos_table.setMinimumHeight(130)
        self.photos_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        c_sess.body_layout.addWidget(self.photos_table)
        lay.addWidget(c_sess)

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------

    def _speaker_mode(self) -> str:
        return self.speaker_mode_seg.value() or "single"

    def _is_ready(self) -> bool:
        return required_fields_ready(self.folder_field.text(), self.name_field.text(), self.date_field.text())

    def _on_form_changed(self) -> None:
        self._update_resolved_paths(self.folder_field.text().strip())
        warns = optional_warnings(self.organiser_field.text(), self.venue_field.text()) if self._is_ready() else []
        self.warning_label.setText(("WARNING: " + " | ".join(warns)) if warns else "")
        self._refresh_button_states()

    def _update_resolved_paths(self, root: str) -> None:
        paths = self.controller.resolve_paths(root)
        if not paths:
            for lbl in (self.lbl_path_root, self.lbl_path_data, self.lbl_path_scribe, self.lbl_path_manifest):
                lbl.set_path("")
            return
        self.lbl_path_root.set_path(paths["event_root"])
        self.lbl_path_data.set_path(paths["data"])
        self.lbl_path_scribe.set_path(paths["scribe"])
        self.lbl_path_manifest.set_path(paths["manifest"])

    def _on_date_blur(self) -> None:
        self.date_field.set_error("")
        hint = validate_date_hint(self.date_field.text())
        self.date_field.message_label.setText(hint)
        if hint:
            self.date_field.message_label.setProperty("ssRole", "hint")
            self.date_field.message_label.style().unpolish(self.date_field.message_label)
            self.date_field.message_label.style().polish(self.date_field.message_label)

    def _refresh_button_states(self) -> None:
        ready = self._is_ready()
        has_folder = bool(self.folder_field.text().strip())
        self.btn_dry_run.setEnabled(ready and self._data_exists)
        self.btn_confirm_move.setEnabled(can_move_files(ready, self.current_preview is not None, self._manifest_unresolved))
        self.btn_undo.setEnabled(has_folder)
        self.btn_detect.setEnabled(ready and self._has_videos)
        # Save Manifest is NEVER blocked by manifest notice!
        self.btn_save.setEnabled(can_save_manifest(ready, bool(self.sessions)))
        # Enroll Voice Profile is live in Q4
        self.btn_enroll.setEnabled(self._on_enroll_requested is not None)

    def _hide_notice(self) -> None:
        self._manifest_unresolved = False
        self._conflict_info = None
        self.notice_label.setText("")
        self.btn_relink.hide()
        self.btn_open_other.hide()
        self.btn_start_new.hide()

    def _show_moved_notice(self, info: dict) -> None:
        self._hide_notice()
        self._manifest_unresolved = True
        self._conflict_info = info
        stored = info.get("stored_event_root") or "(previous path unknown)"
        msg = "This event was moved. Re-link manifest to this folder?"
        self.status_banner.set_message(msg, "warn")
        self.notice_label.setText(f"Previous path: {stored}")
        self.btn_relink.show()
        self._refresh_button_states()

    def _show_other_event_notice(self, info: dict) -> None:
        self._hide_notice()
        self._manifest_unresolved = True
        self._conflict_info = info
        ev_name = info.get("event_name") or "(unnamed event)"
        stored = info.get("stored_event_root") or "(path not recorded)"
        m_id = info.get("manifest_uuid") or info.get("event_id") or "(legacy)"
        self.status_banner.set_message(f"This manifest belongs to another event: '{ev_name}' (id: {m_id}).", "error")
        self.notice_label.setText(f"Original folder: {stored}")
        if stored and os.path.isdir(stored):
            self.btn_open_other.show()
        self.btn_start_new.show()
        self._refresh_button_states()

    # ------------------------------------------------------------------
    # Async task runner
    # ------------------------------------------------------------------

    def _submit(self, fn: Callable, *args, on_result: Optional[Callable] = None, on_error: Optional[Callable] = None) -> AsyncTask:
        self.cancel_active_task()
        self.btn_cancel.setEnabled(True)
        task = AsyncTask(fn, *args, token=CancellationToken())
        task.signals.progress.connect(lambda p, s: self.progress_bar.set_progress(p, s))
        if on_result:
            task.signals.result.connect(on_result)
        task.signals.error.connect(on_error or self._on_worker_error)
        task.signals.cancelled.connect(lambda: self.status_banner.set_message("Operation cancelled.", "warn"))
        task.signals.finished.connect(lambda: self.btn_cancel.setEnabled(False))
        self._active_task = task
        self._pool.start(task)
        return task

    def cancel_active_task(self) -> None:
        if self._active_task is not None:
            self._active_task.cancel()

    def _on_worker_error(self, err: str) -> None:
        self.status_banner.set_message(err, "error")
        self.progress_bar.set_progress(0, f"Error: {err}", animate=False)
        self._toast_cb(err)

    # ------------------------------------------------------------------
    # Actions (all I/O delegated to AsyncTask)
    # ------------------------------------------------------------------

    def _on_folder_edited(self) -> None:
        typed = self.folder_field.text().strip()
        if typed:
            self.load_event_folder(typed)

    def _on_browse(self) -> None:
        start = self.controller.events_root if os.path.isdir(self.controller.events_root) else os.getcwd()
        chosen = QFileDialog.getExistingDirectory(self, "Select Event Root Folder", start)
        if chosen:
            self.load_event_folder(os.path.normpath(chosen))

    def _on_scan_events(self) -> None:
        self._submit(self.controller.worker_scan_events, on_result=self._show_scan_picker)

    def _show_scan_picker(self, items: List[str]) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("Select Event")
        dlg.resize(440, 360)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel(f"Available Events in {self.controller.events_root}:"))
        lb = QListWidget()
        lb.addItems(items)
        lay.addWidget(lb, 1)
        btns = QHBoxLayout()
        btns.addStretch(1)
        ok_b = PrimaryButton("Select")
        cancel_b = SecondaryButton("Cancel")
        ok_b.clicked.connect(dlg.accept)
        cancel_b.clicked.connect(dlg.reject)
        lb.itemDoubleClicked.connect(lambda _it: dlg.accept())
        btns.addWidget(cancel_b)
        btns.addWidget(ok_b)
        lay.addLayout(btns)
        if dlg.exec() == QDialog.DialogCode.Accepted and lb.currentItem():
            self.load_event_folder(os.path.join(self.controller.events_root, lb.currentItem().text()))

    def load_event_folder(self, event_root: str, _from_context: bool = False) -> AsyncTask:
        self._hide_notice()
        self.current_preview = None
        display_root = os.path.normpath(event_root.strip()) if event_root.strip() else ""
        self.folder_field.setText(display_root)
        self._update_resolved_paths(display_root)
        if display_root and not _from_context and self.event_context is not None:
            self._suppress_ctx_sync = True
            try:
                self.event_context.set_current_event(display_root, source="stage2")
            finally:
                self._suppress_ctx_sync = False
        return self._submit(self.controller.worker_load_event, display_root, on_result=self._on_event_loaded)

    def _on_context_event_changed(self, event_root: str, _event_name: str, source: str) -> None:
        if source == "stage2" or self._suppress_ctx_sync or not event_root:
            return
        cur = os.path.normcase(self.folder_field.text().strip()) if self.folder_field.text().strip() else ""
        if cur != os.path.normcase(event_root):
            self.load_event_folder(event_root, _from_context=True)

    def _on_event_loaded(self, payload: Dict) -> None:
        self._data_exists = bool(payload.get("data_exists"))
        self._has_videos = bool(payload.get("has_videos"))
        state = payload.get("manifest_state")
        if state == "moved":
            self._show_moved_notice(payload.get("match_info") or {})
            return
        if state == "other_event":
            self._show_other_event_notice(payload.get("match_info") or {})
            return
        if state == "corrupt":
            self.status_banner.set_message(payload.get("error", "Manifest corrupt."), "error")
            self._refresh_button_states()
            return
        if state == "missing":
            self.sessions = []
            self.clips = []
            self.photos = []
            self.unassigned_photos = []
            self.event_id = ""
            self.manifest_uuid = ""
            self.sessions_model.set_sessions([])
            self.photos_model.set_photos([])
            self.status_banner.set_message("No manifest.json found for this event. Run media separation and Detect Sessions.", "info")
            self._refresh_button_states()
            return

        # Matching manifest
        ev = payload.get("event") or {}
        self.event_id = ev.get("event_id", "")
        self.manifest_uuid = ev.get("manifest_uuid", "")
        if ev.get("name"):
            self.name_field.setText(ev["name"])
        if ev.get("date"):
            self.date_field.setText(ev["date"])
            self._on_date_blur()
        if ev.get("organiser"):
            self.organiser_field.setText(ev["organiser"])
        if ev.get("venue"):
            self.venue_field.setText(ev["venue"])
        if ev.get("sponsors"):
            self.sponsors_field.setText(ev["sponsors"])
        if ev.get("speaker_mode") == "panel":
            self.radio_panel.setChecked(True)
        else:
            self.radio_single.setChecked(True)

        st = payload.get("settings") or {}
        if "session_gap_threshold_seconds" in st:
            self.gap_spin.setValue(float(st["session_gap_threshold_seconds"]) / 60.0)
        if "photo_grace_seconds" in st:
            self.grace_spin.setValue(float(st["photo_grace_seconds"]) / 60.0)

        self.sessions = payload.get("sessions") or []
        self.clips = payload.get("clips") or []
        self.photos = payload.get("photos") or []
        self.unassigned_photos = payload.get("unassigned_photos") or []
        self.sessions_model.set_sessions(self.sessions)
        self.photos_model.set_photos(self.photos)
        if payload.get("mapping_text"):
            self.mapping_edit.setPlainText(payload["mapping_text"])

        notes = []
        if payload.get("legacy_backup"):
            notes.append(f"Added stable manifest UUID (backup: {os.path.basename(payload['legacy_backup'])}).")
        if payload.get("relink_backup"):
            notes.append(f"Re-linked manifest (backup: {os.path.basename(payload['relink_backup'])}).")
        if payload.get("missing_clips"):
            notes.append(f"{len(payload['missing_clips'])} clip(s) missing from disk")
        if payload.get("new_files"):
            notes.append(f"{len(payload['new_files'])} new file(s) on disk")

        if payload.get("missing_clips") or payload.get("new_files"):
            self.status_banner.set_message(" | ".join(notes), "warn")
        else:
            prefix = (" | ".join(notes) + "  ") if notes else ""
            self.status_banner.set_message(
                f"{prefix}Loaded manifest with {len(self.sessions)} session(s), {len(self.clips)} clip(s). All files verified on disk.",
                "success",
            )
        self._refresh_button_states()

    def _on_relink(self) -> None:
        self._submit(self.controller.worker_relink_manifest, self.folder_field.text().strip(), on_result=self._on_event_loaded)

    def _on_open_other_event(self) -> None:
        stored = (self._conflict_info or {}).get("stored_event_root", "")
        if stored and os.path.isdir(stored):
            self.load_event_folder(stored)

    def _on_start_new_manifest(self) -> None:
        def _done(backup_path: str) -> None:
            self._hide_notice()
            self.event_id = ""
            self.manifest_uuid = ""
            self.status_banner.set_message(
                f"Previous manifest backed up to {os.path.basename(backup_path)}. Ready for a new manifest.", "info"
            )
            self._refresh_button_states()

        self._submit(self.controller.worker_archive_manifest, self.folder_field.text().strip(), on_result=_done)

    def run_dry_run(self) -> AsyncTask:
        def _done(preview: SeparationPreview) -> None:
            self.current_preview = preview
            total = preview.video_count + preview.photo_count
            if total == 0:
                self.status_banner.set_message(
                    f"Dry-run: nothing to move ({preview.already_separated_count} already separated, {preview.unknown_count} unknown).",
                    "info",
                )
            else:
                self.status_banner.set_message(
                    f"Dry-run OK: {preview.video_count} videos, {preview.photo_count} photos, {preview.collision_count} collisions.",
                    "info",
                )
            self._refresh_button_states()

        return self._submit(self.controller.worker_dry_run, self.folder_field.text().strip(), on_result=_done)

    def run_confirm_move(self) -> Optional[AsyncTask]:
        if self._manifest_unresolved:
            self.status_banner.set_message("Resolve the manifest notice before moving files.", "warn")
            return None

        def _done(res) -> None:
            self.current_preview = None
            kind = "success" if res.success else "error"
            self.status_banner.set_message(res.message, kind)
            self._refresh_button_states()

        return self._submit(self.controller.worker_confirm_move, self.folder_field.text().strip(), on_result=_done)

    def run_undo(self) -> AsyncTask:
        def _done(res) -> None:
            self.current_preview = None
            self.status_banner.set_message(res.message, "success" if res.success else "error")
            self._refresh_button_states()

        return self._submit(self.controller.worker_undo_separation, self.folder_field.text().strip(), on_result=_done)

    def run_detect_sessions(self) -> AsyncTask:
        def _done(res: Dict) -> None:
            if not res:
                return
            self.sessions = res["sessions"]
            self.clips = res["clips"]
            self.photos = res["photos"]
            self.unassigned_photos = res["unassigned_photos"]
            self.sessions_model.set_sessions(self.sessions)
            self.photos_model.set_photos(self.photos)
            warns = res.get("mapping_warnings") or []
            msg = f"Detected {len(self.sessions)} session(s), {len(self.clips)} clip(s), {len(self.photos)} photo(s)."
            self.status_banner.set_message(msg + (f" Warnings: {'; '.join(warns)}" if warns else ""), "warn" if warns else "success")
            self._refresh_button_states()

        return self._submit(
            self.controller.worker_detect_sessions,
            self.folder_field.text().strip(),
            self.gap_spin.value(),
            self.grace_spin.value(),
            self.mapping_edit.toPlainText(),
            self._speaker_mode(),
            on_result=_done,
        )

    def run_save_manifest(self) -> AsyncTask:
        ev = EventDetails(
            event_name=self.name_field.text().strip(),
            date=self.date_field.text().strip(),
            organiser=self.organiser_field.text().strip(),
            venue=self.venue_field.text().strip(),
            sponsors=self.sponsors_field.text().strip() or None,
            speaker_mode=self._speaker_mode(),
            event_id=self.event_id or None,
            manifest_uuid=self.manifest_uuid or None,
        )

        def _done(res: Dict) -> None:
            self.event_id = res.get("event_id", self.event_id)
            self.manifest_uuid = res.get("manifest_uuid", self.manifest_uuid)
            self._hide_notice()
            self.status_banner.set_message(f"Manifest saved to {res['manifest_path']}", "success")
            self._toast_cb("Manifest saved.")
            if self.event_context is not None and self.folder_field.text().strip():
                self._suppress_ctx_sync = True
                try:
                    self.event_context.set_current_event(
                        self.folder_field.text().strip(),
                        event_name=ev.event_name,
                        source="stage2",
                    )
                finally:
                    self._suppress_ctx_sync = False
            self._refresh_button_states()

        return self._submit(
            self.controller.worker_save_manifest,
            self.folder_field.text().strip(),
            ev,
            self.sessions,
            self.unassigned_photos,
            self.gap_spin.value(),
            self.grace_spin.value(),
            on_result=_done,
        )
