"""
gui_qt/views/stage3_view.py

Phase S3UX — Redesigned Stage 3 Main Screen in Qt (widgets only; zero business logic).
Features:
  - Top "Event" card: event name, middle-elided folder path (full path tooltip),
    Load / Reload, Browse..., Recent events menu (max 8 from EventContext)
  - "Model" card: shared two-part ModelChooserWidget (Local | Cloud API),
    Language selector, Cloud Test button, one-click Local fallback button
  - Grouped Action bar: Run | Review | Tools (gracefully wraps on narrow screens)
  - Single-line wrapping Banner with Details expander (masked non-warning traceback)
    and optional Reload button for deferred Stage 2 event changes
  - Virtualized Clip Table (QAbstractTableModel) + continuous selection bar + Totals
  - Progress card: Clip x of y · stage, ProgressBar %, ETA, GPU/VRAM, Elapsed;
    monospace console log with auto-scroll, Copy log (visible only), Show warnings toggle
  - Shared EventContext sync (defers switch if a run is active)
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import QPoint, QRect, QSize, QThreadPool, QTimer, Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QMenu,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ..controllers.event_context import EventContext
from ..controllers.providers_controller import ProvidersController
from ..controllers.stage3_controller import (
    LoadedEvent,
    Stage3Controller,
    Stage3Totals,
    format_duration_hhmmss,
    format_failover_time,
)
from ..theme.tokens import FONT_FAMILY_CODE, SPACE
from ..workers.async_task import AsyncTask, CancellationToken
from .components import (
    Banner,
    Card,
    DangerButton,
    EmptyState,
    PrimaryButton,
    ProgressBar,
    SecondaryButton,
    SectionHeader,
)
from .model_chooser import ModelChooserWidget, ReTranscribeDialog
from .providers_dialog import ProvidersDialog
from .stage3_models import Stage3ClipTableModel


class _ElidedPathLabel(QLabel):
    """Middle-elides long filesystem paths with full path in tooltip."""

    def __init__(self, placeholder: str = "No event selected", parent: Optional[QWidget] = None) -> None:
        super().__init__(placeholder, parent)
        self._placeholder = placeholder
        self._full_path = ""
        self.setProperty("ssRole", "code")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(80)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(80, max(18, super().minimumSizeHint().height()))

    def path(self) -> str:
        return self._full_path

    def set_path(self, path: str) -> None:
        self._full_path = os.path.normpath(path.strip()) if (path or "").strip() else ""
        self.setToolTip(self._full_path)
        self._refresh()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._refresh()

    def _refresh(self) -> None:
        if not self._full_path:
            self.setText(self._placeholder)
            return
        avail = max(80, self.width() - 6)
        fm = QFontMetrics(self.font())
        self.setText(fm.elidedText(self._full_path, Qt.TextElideMode.ElideMiddle, avail))


class _FlowLayout(QLayout):
    """Simple Qt flow layout so action groups stay single-row when wide and wrap cleanly when narrow."""

    def __init__(self, parent: Optional[QWidget] = None, h_spacing: int = 6, v_spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: List[Any] = []
        self._h_space = h_spacing
        self._v_space = v_spacing

    def addItem(self, item) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        sz = QSize()
        for it in self._items:
            sz = sz.expandedTo(it.minimumSize())
        m = self.contentsMargins()
        return sz + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x = eff.x()
        y = eff.y()
        line_h = 0
        for it in self._items:
            w = it.widget()
            if w is not None and not w.isVisible() and not test_only:
                continue
            hint = it.sizeHint()
            next_x = x + hint.width() + self._h_space
            if next_x - self._h_space > eff.right() and line_h > 0:
                x = eff.x()
                y = y + line_h + self._v_space
                next_x = x + hint.width() + self._h_space
                line_h = 0
            if not test_only:
                it.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_h = max(line_h, hint.height())
        return y + line_h - rect.y() + m.bottom()


class _ActionGroup(QWidget):
    """Visually grouped horizontal strip of related buttons with small uppercase caption."""

    def __init__(self, title: str, widgets: List[QWidget], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, SPACE["sm"], 0)
        lay.setSpacing(SPACE["xs"])
        lbl = QLabel(f"{title}:")
        lbl.setProperty("ssRole", "hint")
        lay.addWidget(lbl)
        for w in widgets:
            lay.addWidget(w)


class Stage3View(QWidget):
    """Stage 3: Transcription screen backed by pure-Python Stage3Controller + EventContext."""

    TELEMETRY_INTERVAL_MS = 250  # <= 4 Hz UI telemetry cap

    def __init__(
        self,
        controller: Stage3Controller,
        theme_mode: str = "light",
        on_vault_gate_blocked: Optional[Callable[[str, bool], bool]] = None,
        on_manage_apis: Optional[Callable[[], None]] = None,
        apis_controller=None,
        event_context: Optional[EventContext] = None,
        gpu_total_vram_mb: Optional[int] = None,
        cache_dir: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme_mode = theme_mode
        self._on_vault_gate_blocked = on_vault_gate_blocked
        self._on_manage_apis = on_manage_apis
        self.apis_controller = apis_controller
        self.event_context = event_context
        self._pool = QThreadPool.globalInstance()
        self._active_task: Optional[AsyncTask] = None
        self._loaded: Optional[LoadedEvent] = None
        self._pending_event_root: str = ""
        self._deferred_event_root: str = ""
        self._last_banner_text: str = ""
        self._last_log_text: str = ""
        self._error_details_text: str = ""
        self._suppress_ctx_sync = False

        self._telemetry_timer = QTimer(self)
        self._telemetry_timer.setInterval(self.TELEMETRY_INTERVAL_MS)
        self._telemetry_timer.timeout.connect(self._poll_telemetry)

        self.providers_ctrl = ProvidersController()
        self._avail_timer = QTimer(self)
        self._avail_timer.setInterval(60_000)
        self._avail_timer.timeout.connect(lambda: self.check_models_async(force=False))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(scroll)

        body = QWidget()
        scroll.setWidget(body)
        root = QVBoxLayout(body)
        root.setContentsMargins(SPACE["md"], SPACE["sm"], SPACE["md"], SPACE["sm"])
        root.setSpacing(SPACE["sm"])

        # ── Card 1: Event ────────────────────────────────────────────────
        c_event = Card(padding=SPACE["sm"] + 2)
        ev_hdr = QHBoxLayout()
        ev_hdr.setSpacing(SPACE["sm"])
        ev_title = QLabel("Event")
        ev_title.setProperty("ssRole", "sectionTitle")
        self.event_name_label = QLabel("No event loaded")
        self.event_name_label.setProperty("ssRole", "fieldLabel")
        self.event_name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.event_name_label.setMinimumWidth(60)
        ev_hdr.addWidget(ev_title)
        ev_hdr.addWidget(self.event_name_label, 1)
        self.btn_recent = SecondaryButton("Recent events ▾")
        self.btn_recent.clicked.connect(self._show_recent_events_menu)
        self.btn_browse = SecondaryButton("Browse…")
        self.btn_browse.clicked.connect(self._on_browse)
        self.btn_reload = SecondaryButton("Load / Reload")
        self.btn_reload.clicked.connect(lambda: self.load_event_async())
        ev_hdr.addWidget(self.btn_recent)
        ev_hdr.addWidget(self.btn_browse)
        ev_hdr.addWidget(self.btn_reload)
        c_event.body_layout.addLayout(ev_hdr)

        ev_path_row = QHBoxLayout()
        ev_path_row.setSpacing(SPACE["xs"])
        lbl_dir = QLabel("Folder:")
        lbl_dir.setProperty("ssRole", "hint")
        self.event_path_label = _ElidedPathLabel("Select an event folder containing scribe\\manifest.json")
        ev_path_row.addWidget(lbl_dir)
        ev_path_row.addWidget(self.event_path_label, 1)
        c_event.body_layout.addLayout(ev_path_row)
        root.addWidget(c_event)

        # ── Card 2: Model (Local | Cloud API) ────────────────────────────
        c_model = Card(padding=SPACE["sm"] + 2)
        self.model_chooser = ModelChooserWidget(
            providers_ctrl=self.providers_ctrl,
            event_context=self.event_context,
            gpu_total_vram_mb=gpu_total_vram_mb,
            cache_dir=cache_dir,
            show_save_default=True,
            vault_unlocked_fn=(lambda: self.controller.vault.is_unlocked()),
            parent=c_model,
        )
        self.model_chooser.check_models_requested.connect(lambda: self.check_models_async(force=True))
        self.model_chooser.manage_apis_requested.connect(self.open_providers_dialog)
        self.model_chooser.selection_changed.connect(lambda _m: self._update_chunk_plan_banner())
        self.model_chooser.mode_changed.connect(self._on_model_mode_changed)
        c_model.body_layout.addWidget(self.model_chooser)

        lang_row = QHBoxLayout()
        lang_row.setSpacing(SPACE["sm"])
        lbl_lang = QLabel("Language:")
        lbl_lang.setProperty("ssRole", "fieldLabel")
        self.lang_combo = QComboBox()
        self.lang_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.lang_combo.setMinimumContentsLength(10)
        for label, code in self.controller.get_language_options():
            self.lang_combo.addItem(label, code)
        self.btn_cloud_test = SecondaryButton("Cloud Test")
        self.btn_cloud_test.clicked.connect(self.run_cloud_test)
        self.btn_cloud_test.setVisible(False)
        self.btn_use_turbo_fallback = SecondaryButton("Use Local Whisper medium")
        self.btn_use_turbo_fallback.hide()
        self.btn_use_turbo_fallback.clicked.connect(self._switch_to_local_fallback)
        lang_row.addWidget(lbl_lang)
        lang_row.addWidget(self.lang_combo)
        lang_row.addWidget(self.btn_cloud_test)
        lang_row.addWidget(self.btn_use_turbo_fallback)
        lang_row.addStretch(1)
        c_model.body_layout.addLayout(lang_row)
        root.addWidget(c_model)

        # Compatibility aliases for existing tests / callers
        self.model_combo = self.model_chooser.local_combo
        self.btn_providers = self.model_chooser.btn_manage_apis
        self.save_event_default_cb = self.model_chooser.save_default_cb

        # ── Action Bar (grouped: Run | Review | Tools; wraps cleanly) ────
        self.btn_transcribe = PrimaryButton("Transcribe Selected")
        self.btn_transcribe.clicked.connect(lambda: self.start_transcription("selected"))
        self.btn_batch = SecondaryButton("Transcribe All")
        self.btn_batch.clicked.connect(lambda: self.start_transcription("batch"))
        self.btn_retry = SecondaryButton("Retry Failed")
        self.btn_retry.clicked.connect(lambda: self.start_transcription("retry_failed"))
        self.btn_retranscribe = SecondaryButton("Re-transcribe")
        self.btn_retranscribe.clicked.connect(self.open_retranscribe_dialog)
        self.btn_stop = DangerButton("Stop")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop_active_run)

        self.btn_approve = SecondaryButton("Approve")
        self.btn_approve.clicked.connect(self.approve_selected)
        self.btn_combine = SecondaryButton("Combine")
        self.btn_combine.clicked.connect(self.combine_approved)

        self.btn_viewer_stub = SecondaryButton("Viewer")
        self.btn_viewer_stub.setEnabled(False)
        self.btn_viewer_stub.setToolTip("Transcript viewer/editor arrives in Phase Q5b.")
        self.btn_reid_stub = SecondaryButton("Re-Identify")
        self.btn_reid_stub.setEnabled(False)
        self.btn_reid_stub.setToolTip("Re-Identify dialog arrives in Phase Q5b.")
        self.btn_usage_stub = SecondaryButton("Usage")
        self.btn_usage_stub.setEnabled(False)
        self.btn_usage_stub.setToolTip("Usage view arrives in Phase Q5b.")

        act_card = QWidget()
        act_flow = _FlowLayout(act_card, h_spacing=SPACE["xs"], v_spacing=SPACE["xs"])
        act_flow.setContentsMargins(0, 0, 0, 0)
        for grp_title, grp_widgets in (
            ("Run", [self.btn_transcribe, self.btn_batch, self.btn_retry, self.btn_retranscribe, self.btn_stop]),
            ("Review", [self.btn_approve, self.btn_combine]),
            ("Tools", [self.btn_viewer_stub, self.btn_reid_stub, self.btn_usage_stub]),
        ):
            glbl = QLabel(f"{grp_title}:")
            glbl.setProperty("ssRole", "hint")
            act_flow.addWidget(glbl)
            for w in grp_widgets:
                act_flow.addWidget(w)
        root.addWidget(act_card)

        # ── Expandable Banner (1 line, wraps, Details & deferred Reload) ─
        banner_box = QVBoxLayout()
        banner_box.setSpacing(SPACE["xs"])
        banner_row = QHBoxLayout()
        banner_row.setSpacing(SPACE["xs"])
        self.banner = Banner("Select an event folder and click 'Load / Reload' to inspect clips.", "info")
        self.banner.setMinimumHeight(38)
        self.banner.setMaximumHeight(92)
        self.banner.text_label.setWordWrap(True)
        banner_row.addWidget(self.banner, 1)

        self.btn_reload_deferred = PrimaryButton("Reload")
        self.btn_reload_deferred.hide()
        self.btn_reload_deferred.clicked.connect(self._apply_deferred_event_reload)
        banner_row.addWidget(self.btn_reload_deferred)

        self.btn_details = SecondaryButton("Details ▾")
        self.btn_details.setCheckable(True)
        self.btn_details.hide()
        self.btn_details.toggled.connect(self._toggle_error_details)
        banner_row.addWidget(self.btn_details)
        banner_box.addLayout(banner_row)

        self.details_view = QPlainTextEdit()
        self.details_view.setReadOnly(True)
        self.details_view.setMaximumHeight(120)
        self.details_view.setFont(QFont("Consolas", 9))
        self.details_view.hide()
        banner_box.addWidget(self.details_view)
        root.addLayout(banner_box)

        # ── Clip Table (virtualized) + EmptyState ────────────────────────
        self.empty_state = EmptyState(
            title="No event loaded",
            description="Choose an event in Stage 2 or above to view clips, statuses, durations, and approvals.",
            theme_mode=self._theme_mode,
        )
        root.addWidget(self.empty_state, 1)

        self.model = Stage3ClipTableModel([], mode=self._theme_mode, parent=self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.table.verticalHeader().setMinimumSectionSize(28)
        self.table.setMinimumHeight(210)
        self.table.setSortingEnabled(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 36)
        self.table.setColumnWidth(2, 100)
        self.table.setColumnWidth(3, 44)
        self.table.setColumnWidth(4, 72)
        self.table.setColumnWidth(5, 118)
        self.table.setColumnWidth(6, 78)
        self.table.setColumnWidth(7, 62)
        self.table.setColumnWidth(8, 72)
        self.table.setColumnWidth(9, 72)
        self.table.setColumnWidth(10, 128)
        self.table.hide()
        if self.table.selectionModel() is not None:
            self.table.selectionModel().selectionChanged.connect(lambda *_: self._update_chunk_plan_banner())
        root.addWidget(self.table, 1)

        # Totals strip
        self.totals_label = QLabel("Total: 0 clips  |  Duration: 00:00:00  |  Time: 00:00:00  |  Failover: —  |  0 approved")
        self.totals_label.setProperty("ssRole", "fieldLabel")
        self.totals_label.setWordWrap(True)
        root.addWidget(self.totals_label)

        # ── Progress Card ────────────────────────────────────────────────
        c_tel = Card(padding=SPACE["sm"] + 2)
        tel_hdr = QHBoxLayout()
        tel_hdr.setSpacing(SPACE["md"])
        self.status_line_label = QLabel("Idle")
        self.status_line_label.setProperty("ssRole", "fieldLabel")
        self.status_line_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.status_line_label.setMinimumWidth(60)
        self.eta_label = QLabel("ETA: —")
        self.eta_label.setProperty("ssRole", "hint")
        self.gpu_label = QLabel("GPU/VRAM: Idle")
        self.gpu_label.setProperty("ssRole", "hint")
        self.elapsed_label = QLabel("Elapsed: 00:00:00")
        self.elapsed_label.setProperty("ssRole", "hint")
        tel_hdr.addWidget(self.status_line_label, 1)
        tel_hdr.addWidget(self.eta_label)
        tel_hdr.addWidget(self.gpu_label)
        tel_hdr.addWidget(self.elapsed_label)
        c_tel.body_layout.addLayout(tel_hdr)

        self.progress_bar = ProgressBar("Ready")
        c_tel.body_layout.addWidget(self.progress_bar)

        log_hdr = QHBoxLayout()
        log_hdr.setSpacing(SPACE["sm"])
        lbl_log = QLabel("Console log")
        lbl_log.setProperty("ssRole", "hint")
        self.show_warnings_cb = QCheckBox("Show warnings")
        self.show_warnings_cb.setChecked(False)
        self.show_warnings_cb.toggled.connect(lambda _c: self._refresh_log_view())
        self.btn_copy_log = SecondaryButton("Copy log")
        self.btn_copy_log.clicked.connect(self._copy_visible_log)
        log_hdr.addWidget(lbl_log)
        log_hdr.addStretch(1)
        log_hdr.addWidget(self.show_warnings_cb)
        log_hdr.addWidget(self.btn_copy_log)
        c_tel.body_layout.addLayout(log_hdr)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(115)
        self.log_view.setFont(QFont("Consolas", 9))
        self.log_view.setPlaceholderText("Run output appears here (warnings hidden by default)...")
        c_tel.body_layout.addWidget(self.log_view)
        root.addWidget(c_tel)

        # Subscribe to shared EventContext
        if self.event_context is not None:
            self.event_context.add_listener(self._on_context_event_changed)
            if self.event_context.current_event_root:
                self._pending_event_root = self.event_context.current_event_root
                self.event_path_label.set_path(self._pending_event_root)
                self.event_name_label.setText(self.event_context.current_event_name or os.path.basename(self._pending_event_root))

    # -- Shared EventContext callbacks --
    def _on_context_event_changed(self, event_root: str, event_name: str, source: str) -> None:
        if source == "stage3" or self._suppress_ctx_sync or not event_root:
            return
        if self._loaded and os.path.normcase(event_root) == os.path.normcase(self._loaded.event_root):
            if event_name:
                self.event_name_label.setText(event_name)
            return
        if self.controller.is_running():
            self._deferred_event_root = event_root
            src_label = "Stage 2" if source == "stage2" else "another tab"
            self._set_banner(f"Event changed in {src_label}. Reload?", "warn")
            self.btn_reload_deferred.show()
            return
        if self.isVisible():
            self.load_event_async(event_root, _from_context=True)
        else:
            self._pending_event_root = event_root
            self.event_path_label.set_path(event_root)
            self.event_name_label.setText(event_name or os.path.basename(event_root))

    def _apply_deferred_event_reload(self) -> None:
        if self.controller.is_running():
            self._set_banner("Stop the active run before switching events.", "warn")
            return
        target = self._deferred_event_root
        self._deferred_event_root = ""
        self.btn_reload_deferred.hide()
        if target:
            self.load_event_async(target, _from_context=True)

    def _show_recent_events_menu(self) -> None:
        menu = QMenu(self)
        recents = self.event_context.recent_events if self.event_context is not None else []
        if not recents:
            act = menu.addAction("(No recent events)")
            act.setEnabled(False)
        else:
            for p in recents:
                label = f"{os.path.basename(p) or p}  —  {p}"
                if len(label) > 90:
                    label = label[:42] + "…" + label[-45:]
                act = menu.addAction(label)
                act.setToolTip(p)
                act.triggered.connect(lambda _checked=False, path=p: self.load_event_async(path))
        menu.exec(self.btn_recent.mapToGlobal(self.btn_recent.rect().bottomLeft()))

    # -- Banner & Details helpers --
    def _set_banner(self, text: str, kind: str = "info", details: str = "") -> None:
        self._last_banner_text = text
        self.banner.set_message(text, kind)
        self._error_details_text = details or ""
        if details:
            self.details_view.setPlainText(details)
            self.btn_details.show()
        else:
            self.details_view.clear()
            self.details_view.hide()
            self.btn_details.setChecked(False)
            self.btn_details.hide()

    def _toggle_error_details(self, expanded: bool) -> None:
        self.details_view.setVisible(bool(expanded and self._error_details_text))
        self.btn_details.setText("Details ▴" if expanded else "Details ▾")

    def _on_model_mode_changed(self, mode: str) -> None:
        self.btn_cloud_test.setVisible(mode == "cloud")

    def _copy_visible_log(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self.log_view.toPlainText())

    # -- Cloud checks & theme --
    def check_models_async(self, force: bool = True) -> Optional[AsyncTask]:
        self.model_chooser.set_check_busy(True)
        task = AsyncTask(self.providers_ctrl.worker_check_all_models, force, False, token=CancellationToken())
        task.signals.result.connect(self._on_models_checked)
        task.signals.error.connect(
            lambda msg: (self.model_chooser.set_check_busy(False), self._set_banner(msg, "error"))
        )
        self._active_task = task
        self._pool.start(task)
        return task

    def _on_models_checked(self, payload) -> None:
        results, last_hms = payload
        self.model_chooser.set_check_busy(False)
        if last_hms:
            self.model_chooser.set_last_checked(last_hms)
        self.model_chooser.refresh_cloud_models(availability_map=results)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._avail_timer.isActive():
            self._avail_timer.start()
        if self._pending_event_root and not self.controller.is_running():
            target = self._pending_event_root
            self._pending_event_root = ""
            self.load_event_async(target, _from_context=True)

    def hideEvent(self, event) -> None:  # noqa: N802
        if self._avail_timer.isActive():
            self._avail_timer.stop()
        super().hideEvent(event)

    def open_providers_dialog(self) -> None:
        if self._on_manage_apis is not None:
            self._on_manage_apis()
            return
        dlg = ProvidersDialog(self.providers_ctrl, parent=self)
        dlg.exec()
        self.model_chooser.refresh_cloud_models()

    def set_theme_mode(self, mode: str) -> None:
        self._theme_mode = mode
        self.model.set_theme_mode(mode)
        self.empty_state.apply_theme(mode)

    def apply_theme(self, mode: str) -> None:
        self.set_theme_mode(mode)

    # -- Event loading --
    def _on_browse(self) -> None:
        start = self.event_path_label.path() or ""
        chosen = QFileDialog.getExistingDirectory(self, "Select Event Folder", start)
        if chosen:
            self.load_event_async(os.path.normpath(chosen))

    def load_event_async(self, event_root: Optional[str] = None, _from_context: bool = False) -> Optional[AsyncTask]:
        folder = (event_root if event_root is not None else self.event_path_label.path()).strip()
        if not folder:
            self._set_banner("Choose an event folder first.", "warn")
            return None
        norm = os.path.normpath(folder)
        self.event_path_label.set_path(norm)
        self.btn_reload_deferred.hide()
        self._deferred_event_root = ""
        self._set_banner("Loading manifest and resolving clip paths...", "info")

        if not _from_context and self.event_context is not None:
            self._suppress_ctx_sync = True
            try:
                self.event_context.set_current_event(norm, source="stage3")
            finally:
                self._suppress_ctx_sync = False

        task = AsyncTask(self.controller.worker_load_event_clips, norm, token=CancellationToken())
        task.signals.result.connect(self._on_event_loaded)
        task.signals.error.connect(lambda msg: self._set_banner(f"Load failed: {msg}", "error"))
        self._active_task = task
        self._pool.start(task)
        return task

    def _selected_duration_sec(self) -> float:
        if self._loaded is None:
            return 0.0
        stems = set(self._selected_stems())
        if stems:
            return sum(c.duration_sec for c in self._loaded.clips if c.stem in stems)
        return self._loaded.totals.total_duration_sec

    def _update_chunk_plan_banner(self) -> None:
        if self._loaded is None or self.controller.is_running():
            return
        dur = self._selected_duration_sec()
        self.model_chooser.set_selected_duration(dur)
        mid = self.model_chooser.current_model_id()
        if not mid or self.model_chooser.mode() != "cloud":
            return
        info = self.controller.get_chunk_plan_info(mid, dur)
        if info:
            self._set_banner(info, "info")

    def _on_event_loaded(self, loaded: LoadedEvent) -> None:
        self._loaded = loaded
        ev_name = str((loaded.manifest_data.get("event") or {}).get("name") or os.path.basename(loaded.event_root))
        self.event_name_label.setText(ev_name)
        self.event_path_label.set_path(loaded.event_root)
        if self.event_context is not None:
            self._suppress_ctx_sync = True
            try:
                self.event_context.set_current_event(loaded.event_root, event_name=ev_name, source="stage3")
            finally:
                self._suppress_ctx_sync = False

        self.model.set_rows(loaded.clips)
        has_rows = bool(loaded.clips)
        self.empty_state.setVisible(not has_rows)
        self.table.setVisible(has_rows)
        self._update_totals(loaded.totals)

        # Apply event's saved mode / manifest transcription_provider
        self.model_chooser.set_event(loaded.event_root)
        self.model_chooser.set_selected_duration(loaded.totals.total_duration_sec)
        self.btn_cloud_test.setVisible(self.model_chooser.mode() == "cloud")

        fb_note = ""
        if self.apis_controller is not None:
            chosen_q, fb_note = self.apis_controller.resolve_event_model_with_fallback(loaded.event_root)
            if chosen_q:
                self.model_chooser.select_model(chosen_q)

        if fb_note:
            self._set_banner(fb_note, "warn")
        elif loaded.warnings:
            self._set_banner(" | ".join(loaded.warnings[:2]), "warn")
        else:
            self._set_banner(f"Loaded {len(loaded.clips)} clip(s) from {ev_name}.", "success")

    def _update_totals(self, tot: Stage3Totals) -> None:
        self.totals_label.setText(
            f"Total: {tot.clip_count} clips  |  "
            f"Duration: {format_duration_hhmmss(tot.total_duration_sec)}  |  "
            f"Time: {format_duration_hhmmss(tot.total_time_taken_sec)}  |  "
            f"Failover: {format_failover_time(tot.total_failover_sec)}  |  "
            f"{tot.done_count} done  |  {tot.failed_count} failed  |  {tot.approved_count} approved"
        )

    def _selected_stems(self) -> List[str]:
        sel = self.table.selectionModel()
        if sel is None:
            return []
        stems: List[str] = []
        for idx in sel.selectedRows():
            c = self.model.clip_at(idx.row())
            if c is not None:
                stems.append(c.stem)
        return stems

    def _ensure_vault_gate(self, action_label: str) -> bool:
        allowed, msg, needs_setup = self.controller.check_vault_gate(action=action_label)
        if allowed:
            return True
        self._set_banner(msg or "Unlock the Voice Vault to start transcription.", "warn")
        if self._on_vault_gate_blocked is not None:
            return bool(self._on_vault_gate_blocked(action_label, needs_setup))
        return False

    # -- Actions --
    def run_cloud_test(self) -> Optional[AsyncTask]:
        if not self._ensure_vault_gate("running cloud test"):
            return None
        mid = self.model_chooser.current_model_id() or "nvidia/parakeet-tdt-0.6b-v2"
        task = AsyncTask(self.controller.worker_cloud_test, mid, token=CancellationToken())
        task.signals.result.connect(lambda res: self._set_banner(res[1], "success" if res[0] else "error"))
        task.signals.error.connect(lambda msg: self._set_banner(msg, "error"))
        self._active_task = task
        self._pool.start(task)
        return task

    def open_retranscribe_dialog(self) -> None:
        if not self._ensure_vault_gate("re-transcribing selected clips"):
            return
        if self._loaded is None or not self._loaded.clips:
            self._set_banner("Load an event with clips first.", "warn")
            return
        stems = self._selected_stems()
        if not stems:
            self._set_banner("Select one or more clips to re-transcribe.", "warn")
            return
        dlg = ReTranscribeDialog(
            clip_count=len(stems),
            duration_sec=self._selected_duration_sec(),
            providers_ctrl=self.providers_ctrl,
            event_context=self.event_context,
            event_root=self._loaded.event_root,
            initial_model_id=self.model_chooser.current_model_id(),
            on_manage_apis=self.open_providers_dialog,
            parent=self,
        )
        if dlg.exec() == ReTranscribeDialog.DialogCode.Accepted:
            chosen = dlg.selected_model_id()
            if chosen:
                self.model_chooser.select_model(chosen)
            self.model_chooser.save_default_cb.setChecked(dlg.save_as_default())
            self.start_transcription("retranscribe", model_id_override=chosen)

    def start_transcription(self, mode: str = "selected", model_id_override: Optional[str] = None) -> Optional[AsyncTask]:
        label_map = {
            "selected": "transcribing selected clips",
            "batch": "running batch transcription",
            "retry_failed": "retrying failed clips",
            "retranscribe": "re-transcribing selected clips",
        }
        action_label = label_map.get(mode, "transcribing")
        if not self._ensure_vault_gate(action_label):
            return None
        if self._loaded is None or not self._loaded.clips:
            self._set_banner("Load an event with clips first.", "warn")
            return None
        if self.controller.is_running():
            self._set_banner("A transcription run is already active.", "warn")
            return None

        if mode == "batch":
            targets = [c.stem for c in self._loaded.clips if c.status not in ("Done", "Done (test)", "Edited", "File missing")]
        elif mode == "retry_failed":
            targets = [c.stem for c in self._loaded.clips if c.status == "Failed"]
        else:
            targets = self._selected_stems()
        if not targets:
            self._set_banner(f"No clips matched '{mode}'.", "warn")
            return None

        mid = model_id_override or self.model_chooser.current_model_id() or "whisper-medium"
        lang = str(self.lang_combo.currentData() or "en")
        if self.event_context is not None and self._loaded.event_root:
            self.event_context.set_model_mode(self._loaded.event_root, self.model_chooser.mode())
        if self.model_chooser.save_default_cb.isChecked() and self.apis_controller is not None and self.apis_controller.is_vault_unlocked():
            try:
                from scribe_core.stt_providers import parse_qualified_model_id

                p_id, m_id = parse_qualified_model_id(mid)
                self.apis_controller.zone.set_event_provider_config(self._loaded.event_root, p_id, m_id)
            except Exception:
                pass

        self._set_run_buttons_enabled(running=True)
        self._telemetry_timer.start()

        def _on_clip_ev(_ev: Dict[str, Any]) -> None:
            pass  # Dispatched via QTimer snapshot polling (<= 4 Hz)

        task = AsyncTask(
            self.controller.worker_run_transcription,
            self._loaded,
            targets,
            mid,
            lang,
            action_label,
            _on_clip_ev,
            mode == "retranscribe",
            token=CancellationToken(),
        )
        task.signals.result.connect(self._on_run_finished)
        task.signals.error.connect(self._on_worker_exception)
        task.signals.finished.connect(self._finish_run_ui)
        self._active_task = task
        self._pool.start(task)
        return task

    def _set_run_buttons_enabled(self, running: bool) -> None:
        self.btn_stop.setEnabled(running)
        self.btn_transcribe.setEnabled(not running)
        self.btn_batch.setEnabled(not running)
        self.btn_retry.setEnabled(not running)
        self.btn_retranscribe.setEnabled(not running)

    def _switch_to_local_fallback(self) -> None:
        self.model_chooser.select_model("whisper-medium")
        self.btn_use_turbo_fallback.hide()
        self._set_banner("Switched to local Whisper medium (free, nothing leaves this PC).", "info")

    def _on_worker_exception(self, msg: str) -> None:
        from ..controllers.stage3_controller import classify_worker_error

        friendly, details = classify_worker_error(msg)
        self._set_banner(friendly, "error", details=details)
        self._finish_run_ui()

    def _on_run_finished(self, res: Dict[str, Any]) -> None:
        if res.get("cancelled"):
            self._set_banner(res.get("message", "Stopped."), "warn")
        elif res.get("ok"):
            self.btn_use_turbo_fallback.hide()
            self._set_banner(res.get("message", "Transcription complete."), "success")
        else:
            msg = res.get("friendly_error") or res.get("message") or "Transcription failed."
            details = res.get("error_details") or ""
            if res.get("offer_local_turbo") or "gpu memory" in msg.lower():
                self.btn_use_turbo_fallback.show()
            self._set_banner(msg, "error", details=details)
        self._poll_telemetry()

    def _finish_run_ui(self) -> None:
        self._telemetry_timer.stop()
        self._set_run_buttons_enabled(running=False)
        self._poll_telemetry()

    def stop_active_run(self) -> None:
        self.controller.stop_run()
        if self._active_task is not None:
            self._active_task.cancel()
        self._set_banner("Stopping active transcription and releasing GPU...", "warn")

    def approve_selected(self) -> None:
        """Explicitly ALLOWED while the Vault is locked."""
        if self._loaded is None:
            return
        stems = self._selected_stems()
        if not stems:
            self._set_banner("Select one or more completed clips to approve.", "warn")
            return
        cnt, msg = self.controller.approve_clips(self._loaded.event_root, stems, approved=True)
        for s in stems:
            self.model.update_clip(s, approved=True)
        self._set_banner(msg, "success" if cnt > 0 else "warn")

    def combine_approved(self) -> None:
        """Explicitly ALLOWED while the Vault is locked."""
        if self._loaded is None:
            return
        res = self.controller.combine_approved(self._loaded.event_root, self._loaded.manifest_data)
        summary = res.get("summary") or "No completed transcripts available to combine."
        self._set_banner(f"Combined: {summary}", "success" if res.get("created_files") else "warn")

    # -- Telemetry (<= 4 Hz) --
    def _poll_telemetry(self) -> None:
        snap = self.controller.get_telemetry()
        if snap.running and snap.clip_total > 0:
            header = f"Clip {snap.clip_index} of {snap.clip_total}  ·  {snap.active_stage}"
        elif snap.active_stage and snap.active_stage != "Idle":
            header = snap.active_stage
        else:
            header = "Idle"
        self.status_line_label.setText(header)
        self.progress_bar.set_progress(int(snap.overall_pct), snap.active_clip or header)
        self.eta_label.setText(f"ETA: {snap.eta_text}")
        self.elapsed_label.setText(f"Elapsed: {snap.elapsed_text}")
        if snap.vram_used_mb is not None and snap.vram_total_mb is not None:
            self.gpu_label.setText(f"VRAM: {int(snap.vram_used_mb)} / {int(snap.vram_total_mb)} MB")
        else:
            self.gpu_label.setText("GPU/VRAM: Idle")
        if snap.clip_updates:
            changed = False
            for stem, upd in snap.clip_updates.items():
                if self.model.update_clip(stem, **upd):
                    changed = True
            if changed:
                from ..controllers.stage3_controller import compute_totals

                self._update_totals(compute_totals(self.model.rows()))
        self._last_snap_logs = snap.log_lines
        self._last_snap_warnings = snap.warnings_lines
        self._refresh_log_view()

    def _refresh_log_view(self) -> None:
        logs = list(getattr(self, "_last_snap_logs", []))
        if self.show_warnings_cb.isChecked():
            logs.extend(getattr(self, "_last_snap_warnings", []))
        # Deduplicate: never repeat the exact banner error line verbatim inside the log view header
        joined = "\n".join(logs[-60:])
        if joined != self._last_log_text:
            self._last_log_text = joined
            self.log_view.setPlainText(joined)
            sb = self.log_view.verticalScrollBar()
            sb.setValue(sb.maximum())
