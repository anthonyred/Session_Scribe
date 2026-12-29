"""
gui_qt/views/main_window.py

Session Scribe Qt Main Window Shell (Phase Q1):
  - Top tabs (Stage 2, Stage 3, Stage 4 (Soon), Stage 5 (Soon), optional Demo tab via --demo)
  - Lazy tab creation: each page is constructed on first visit for fast startup (< 2 s)
  - Native window flags (no Win32 <Map> hooks)
  - Window geometry/maximized saved ONCE in closeEvent, never in resize/move handlers
  - Menu bar with View (Theme & Text Size) and Help -> About (cached logo, opens instantly)
"""

from __future__ import annotations

from typing import Dict, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import QMainWindow, QTabWidget, QVBoxLayout, QWidget

from .. import APP_NAME
from ..controllers.shell_controller import ShellController, TabSpec
from ..theme.manager import ThemeManager, get_cached_app_icon
from ..workers.watchdog import UIWatchdog
from .about_dialog import AboutDialog
from .components import Toast
from .placeholders import StagePlaceholderPage


class MainWindow(QMainWindow):
    """Top-tabbed Qt shell with lazy page loading and closeEvent-only geometry persistence."""

    def __init__(
        self,
        theme_manager: Optional[ThemeManager] = None,
        controller: Optional[ShellController] = None,
        demo: bool = False,
        watchdog: Optional[UIWatchdog] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller or ShellController()
        self.theme_manager = theme_manager or ThemeManager()
        self.demo = demo
        self.watchdog = watchdog or UIWatchdog(threshold_ms=50.0)
        self._tab_specs: Dict[int, TabSpec] = {}
        self._created_pages: Dict[int, QWidget] = {}
        self._demo_page: Optional[QWidget] = None
        self._geometry_saves = 0

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(get_cached_app_icon())
        # Native minimize / maximize / close buttons — zero Win32 SetWindowLong hooks
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.setMinimumSize(self.controller.MIN_WIDTH, self.controller.MIN_HEIGHT)
        self._restore_window_geometry()

        # Central top-tab container
        self.tabs = QTabWidget(self)
        self.tabs.setDocumentMode(True)
        self.tabs.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCentralWidget(self.tabs)

        for idx, spec in enumerate(self.controller.tabs):
            host = QWidget()
            host.setLayout(QVBoxLayout())
            host.layout().setContentsMargins(0, 0, 0, 0)
            self._tab_specs[idx] = spec
            self.tabs.addTab(host, spec.title)

        if self.demo:
            demo_idx = self.tabs.count()
            host = QWidget()
            host.setLayout(QVBoxLayout())
            host.layout().setContentsMargins(0, 0, 0, 0)
            self._tab_specs[demo_idx] = TabSpec("demo", "Q1 Demo", False, "Design system & budget proof")
            self.tabs.addTab(host, "Q1 Demo")

        self.toast = Toast(self)
        self._build_menu()
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.theme_manager.theme_changed.connect(lambda _m, _s: self._update_status())

        # Create initial visible page lazily
        if self.demo:
            self.tabs.setCurrentIndex(self.tabs.count() - 1)
        else:
            self._ensure_page_created(0)
        self._update_status()

    def _restore_window_geometry(self) -> None:
        prefs = self.theme_manager.prefs
        w, h = self.controller.clamp_geometry(
            int(prefs.get("window_width", self.controller.DEFAULT_WIDTH)),
            int(prefs.get("window_height", self.controller.DEFAULT_HEIGHT)),
        )
        self.resize(w, h)
        if prefs.get("window_x") is not None and prefs.get("window_y") is not None:
            try:
                self.move(int(prefs["window_x"]), int(prefs["window_y"]))
            except Exception:
                pass
        if bool(prefs.get("window_maximized", False)):
            self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)

    def _build_menu(self) -> None:
        mb = self.menuBar()

        # File
        m_file = mb.addMenu("&File")
        act_exit = QAction("E&xit", self)
        act_exit.triggered.connect(self.close)
        m_file.addAction(act_exit)

        # View (Theme + Text Size)
        m_view = mb.addMenu("&View")
        m_theme = m_view.addMenu("Theme")
        grp_theme = QActionGroup(self)
        grp_theme.setExclusive(True)
        for label, key in (("Follow Windows (System)", "system"), ("Light", "light"), ("Dark", "dark")):
            act = QAction(label, self, checkable=True)
            act.setChecked(self.theme_manager.mode_setting == key)
            act.triggered.connect(lambda _checked, k=key: self.theme_manager.set_mode(k, window=self))
            grp_theme.addAction(act)
            m_theme.addAction(act)

        m_scale = m_view.addMenu("Text Size")
        grp_scale = QActionGroup(self)
        grp_scale.setExclusive(True)
        for label, val in self.controller.TEXT_SCALES:
            act = QAction(label, self, checkable=True)
            act.setChecked(abs(self.theme_manager.text_scale - val) < 0.01)
            act.triggered.connect(lambda _checked, v=val: self.theme_manager.set_text_scale(v, window=self))
            grp_scale.addAction(act)
            m_scale.addAction(act)

        # Help
        m_help = mb.addMenu("&Help")
        act_about = QAction(f"&About {APP_NAME}...", self)
        act_about.triggered.connect(self.show_about_dialog)
        m_help.addAction(act_about)

    def _ensure_page_created(self, index: int) -> Optional[QWidget]:
        if index in self._created_pages:
            return self._created_pages[index]
        spec = self._tab_specs.get(index)
        host = self.tabs.widget(index)
        if spec is None or host is None:
            return None
        with self.watchdog.measure(f"lazy_create_tab:{spec.key}"):
            if spec.key == "demo":
                from .demo_view import DemoView
                page = DemoView(toast_cb=self.toast.show_message, parent=host)
                self._demo_page = page
            elif spec.key == "stage2":
                from .stage2_view import Stage2View
                page = Stage2View(toast_cb=self.toast.show_message, parent=host)
            else:
                page = StagePlaceholderPage(spec.title, spec.subtitle, parent=host)
            host.layout().addWidget(page)
            self._created_pages[index] = page
        return page

    def _on_tab_changed(self, index: int) -> None:
        with self.watchdog.measure(f"tab_switch:{index}"):
            self._ensure_page_created(index)
            self._update_status()

    def _update_status(self) -> None:
        spec = self._tab_specs.get(self.tabs.currentIndex())
        key = spec.key if spec else "stage2"
        self.statusBar().showMessage(
            self.controller.format_status(key, self.theme_manager.resolved_mode(), self.theme_manager.text_scale)
        )

    def show_about_dialog(self, exec_modal: bool = True) -> AboutDialog:
        with self.watchdog.measure("about_dialog"):
            dlg = AboutDialog(self)
            if exec_modal:
                dlg.exec()
            return dlg

    def closeEvent(self, event) -> None:
        # Save window state ONCE on close — never in resize/move handlers.
        is_max = bool(self.windowState() & Qt.WindowState.WindowMaximized)
        geom = self.normalGeometry() if is_max else self.geometry()
        payload = self.controller.build_save_payload(geom.x(), geom.y(), geom.width(), geom.height(), is_max)
        self.theme_manager.save_prefs(payload)
        self._geometry_saves += 1
        if self._demo_page is not None:
            self._demo_page.close()
        super().closeEvent(event)
