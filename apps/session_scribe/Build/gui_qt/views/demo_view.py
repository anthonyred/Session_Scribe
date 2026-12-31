"""
gui_qt/views/demo_view.py

Temporary Phase Q1 --demo screen proving:
  - Every design-system component (Card, SectionHeader, buttons, TextField with reserved error space,
    Banner variants, Badge, ProgressBar with stage label, EmptyState, Toast)
  - AsyncTask worker pool scanning 200 synthetic events + loading 60-clip manifest with progress,
    cancel, and error signals (keeping UI thread < 16 ms)
  - Virtualized 10,000-row transcript table via QTableView + QAbstractTableModel
"""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import QThreadPool, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QScrollArea,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ..controllers.demo_controller import DemoController
from ..theme.tokens import SPACE
from ..workers.async_task import AsyncTask, CancellationToken
from .components import (
    Badge,
    Banner,
    Card,
    DangerButton,
    EmptyState,
    PrimaryButton,
    ProgressBar,
    SecondaryButton,
    SectionHeader,
    TextField,
    TranscriptTableModel,
)


class DemoView(QWidget):
    """Q1 design-system & performance-budget proof screen."""

    def __init__(
        self,
        controller: Optional[DemoController] = None,
        toast_cb: Optional[Callable[[str], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller or DemoController()
        self._toast_cb = toast_cb or (lambda _msg: None)
        self._active_task: Optional[AsyncTask] = None
        self._workspace: dict = {}
        self._pool = QThreadPool.globalInstance()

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

        # Card 1: Form & Components
        c_form = Card()
        c_form.body_layout.addWidget(SectionHeader("Design System Components (Q1 Demo)", "Hover, pressed, focus-ring, and disabled states; zero layout jump on errors."))

        row_badges = QHBoxLayout()
        row_badges.setSpacing(SPACE["sm"])
        row_badges.addWidget(Badge("Info", "info"))
        row_badges.addWidget(Badge("Warning", "warn"))
        row_badges.addWidget(Badge("Error", "error"))
        row_badges.addWidget(Badge("Ready", "success"))
        row_badges.addWidget(Badge("Neutral", "neutral"))
        row_badges.addStretch(1)
        c_form.body_layout.addLayout(row_badges)

        self.name_field = TextField("Event Name", "e.g. Synthetic Summit", hint="Reserved error slot — height stays fixed.")
        self.name_field.edit.textChanged.connect(lambda txt: self.name_field.set_error(self.controller.validate_event_name(txt)))
        c_form.body_layout.addWidget(self.name_field)

        self.banner_info = Banner("Info banner: follows Windows theme automatically with manual Light/Dark switch.", "info")
        self.banner_warn = Banner("Warning banner: example calm notice for non-blocking state.", "warn")
        self.banner_err = Banner("Error banner: high-contrast WCAG AA verified palette.", "error")
        c_form.body_layout.addWidget(self.banner_info)
        c_form.body_layout.addWidget(self.banner_warn)
        c_form.body_layout.addWidget(self.banner_err)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(SPACE["sm"])
        self.btn_primary = PrimaryButton("Show Toast")
        self.btn_primary.clicked.connect(lambda: self._toast_cb("Design system toast (150 ms fade)."))
        self.btn_secondary = SecondaryButton("Toggle Error")
        self.btn_secondary.clicked.connect(self._toggle_sample_error)
        self.btn_danger = DangerButton("Disabled Danger")
        self.btn_danger.setEnabled(False)
        btn_row.addWidget(self.btn_primary)
        btn_row.addWidget(self.btn_secondary)
        btn_row.addWidget(self.btn_danger)
        btn_row.addStretch(1)
        c_form.body_layout.addLayout(btn_row)
        lay.addWidget(c_form)

        # Card 2: AsyncTask Worker Demo (200 events + 60-clip manifest)
        c_async = Card()
        c_async.body_layout.addWidget(
            SectionHeader(
                "Async Loader Demo (200 Events + 60-Clip Manifest)",
                "Runs os.listdir and json.load off the UI thread with progress, cancel, and error signals.",
            )
        )
        self.progress = ProgressBar("Idle — ready to run synthetic scan")
        c_async.body_layout.addWidget(self.progress)

        async_btns = QHBoxLayout()
        async_btns.setSpacing(SPACE["sm"])
        self.btn_run_async = PrimaryButton("Run Async Scan (200 + 60)")
        self.btn_run_async.clicked.connect(lambda: self.start_async_scan(simulate_error=False, step_delay_s=0.12))
        self.btn_err_async = SecondaryButton("Simulate Error")
        self.btn_err_async.clicked.connect(lambda: self.start_async_scan(simulate_error=True, step_delay_s=0.0))
        self.btn_cancel_async = DangerButton("Cancel")
        self.btn_cancel_async.setEnabled(False)
        self.btn_cancel_async.clicked.connect(self.cancel_async_scan)
        async_btns.addWidget(self.btn_run_async)
        async_btns.addWidget(self.btn_err_async)
        async_btns.addWidget(self.btn_cancel_async)
        async_btns.addStretch(1)
        c_async.body_layout.addLayout(async_btns)
        lay.addWidget(c_async)

        # Card 3: 10,000-Row Virtualized Table
        c_tbl = Card()
        c_tbl.body_layout.addWidget(
            SectionHeader("10,000-Row Virtualized Transcript Table", "QTableView + QAbstractTableModel (zero QTableWidget overhead).")
        )
        self.table_model = TranscriptTableModel(self.controller.generate_transcript_rows(10_000), self)
        self.table = QTableView()
        self.table.setModel(self.table_model)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setMinimumHeight(280)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        c_tbl.body_layout.addWidget(self.table)
        lay.addWidget(c_tbl)

        # Card 4: EmptyState showcase
        c_empty = Card()
        self.empty_state = EmptyState(
            "Empty State Component",
            "Displayed when a view has no loaded event or transcript rows yet.",
            parent=c_empty,
        )
        c_empty.body_layout.addWidget(self.empty_state)
        lay.addWidget(c_empty)

    def apply_theme(self, mode: str) -> None:
        self.empty_state.apply_theme(mode)

    def _toggle_sample_error(self) -> None:
        if self.name_field.edit.property("ssInvalid") == "true":
            self.name_field.set_error("")
        else:
            self.name_field.set_error("Sample inline error (notice zero layout shift below).")

    def start_async_scan(self, simulate_error: bool = False, step_delay_s: float = 0.0) -> AsyncTask:
        self.cancel_async_scan()
        self.btn_run_async.setEnabled(False)
        self.btn_cancel_async.setEnabled(True)
        self.progress.set_progress(0, "Starting worker...", animate=False)
        token = CancellationToken()

        def _prepare_and_scan(emit_progress, cancel_token):
            if not self._workspace:
                emit_progress(5, "Creating 200 synthetic event folders off UI thread...")
                self._workspace = self.controller.create_synthetic_workspace()
            return self.controller.scan_and_load_worker(
                emit_progress,
                cancel_token,
                self._workspace["events_dir"],
                self._workspace["manifest_path"],
                simulate_error=simulate_error,
                step_delay_s=step_delay_s,
            )

        task = AsyncTask(_prepare_and_scan, token=token)
        task.signals.progress.connect(lambda pct, st: self.progress.set_progress(pct, st))
        task.signals.result.connect(self._on_async_result)
        task.signals.error.connect(self._on_async_error)
        task.signals.cancelled.connect(self._on_async_cancelled)
        task.signals.finished.connect(self._on_async_finished)
        self._active_task = task
        self._pool.start(task)
        return task

    def cancel_async_scan(self) -> None:
        if self._active_task is not None:
            self._active_task.cancel()

    def _on_async_result(self, payload: dict) -> None:
        msg = f"Loaded {payload.get('event_count', 0)} events and {payload.get('clip_count', 0)} clips off UI thread."
        self.progress.set_progress(100, msg)
        self._toast_cb(msg)

    def _on_async_error(self, err_msg: str) -> None:
        self.progress.set_progress(0, f"Error: {err_msg}", animate=False)
        self._toast_cb(f"Worker error: {err_msg}")

    def _on_async_cancelled(self) -> None:
        self.progress.set_progress(0, "Scan cancelled.", animate=False)
        self._toast_cb("Scan cancelled.")

    def _on_async_finished(self) -> None:
        self.btn_run_async.setEnabled(True)
        self.btn_cancel_async.setEnabled(False)

    def closeEvent(self, event) -> None:
        self.cancel_async_scan()
        if self._workspace.get("root"):
            self.controller.cleanup_synthetic_workspace(self._workspace["root"])
        super().closeEvent(event)

    def __del__(self) -> None:
        try:
            self.controller.cleanup_synthetic_workspace(self._workspace.get("root", ""))
        except Exception:
            pass
