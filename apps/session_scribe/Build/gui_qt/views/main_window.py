"""
gui_qt/views/main_window.py

Session Scribe Qt Main Window Shell (Phase S3UX):
  - Top tabs:
      Stage 1: Setup  (sub-tabs: "APIs" and "Voices", both vault-gated)
      Stage 2: Event Setup & Separation
      Stage 3: Transcription
      Stage 4: OCR & Slides (soon)
      Stage 5: Tech Document (soon)
      (Optional "Q1 Demo" tab when --demo is passed)
  - Shared EventContext passed to Stage 1 (APIs / Voices), Stage 2, and Stage 3
  - Lazy tab creation for fast startup (< 2 s)
  - Window geometry, recent events, reopen flag, and per-event model modes saved ONCE on closeEvent
"""

from __future__ import annotations

import os
from typing import Dict, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import QMainWindow, QPushButton, QTabWidget, QVBoxLayout, QWidget

from scribe_core.voice_vault import VoiceVault

from .. import APP_NAME
from ..controllers.apis_controller import APIsController
from ..controllers.enrollment_controller import EnrollmentController
from ..controllers.event_context import EventContext
from ..controllers.roster_controller import RosterController
from ..controllers.shell_controller import ShellController, TabSpec
from ..controllers.stage3_controller import Stage3Controller
from ..controllers.vault_controller import VaultController
from ..controllers.voices_controller import VoicesController
from ..theme.manager import ThemeManager, get_cached_app_icon
from ..workers.watchdog import UIWatchdog
from .about_dialog import AboutDialog
from .components import Toast
from .enrollment_dialog import VoiceProfileEnrollmentDialog
from .placeholders import StagePlaceholderPage
from .roster_dialogs import EventRosterDialog, GlobalRosterDialog
from .vault_dialogs import (
    ChangePassphraseDialog,
    DestructiveConfirmationDialog,
    ForgotPassphraseDialog,
    InitializeVaultDialog,
    QuarantineManagerDialog,
    TOTPSetupDialog,
    UnlockVaultDialog,
    VaultRequiredForTranscriptionDialog,
)


class MainWindow(QMainWindow):
    """Top-tabbed Qt shell with Stage 1 sub-tabs, shared EventContext & closeEvent-only persistence."""

    def __init__(
        self,
        theme_manager: Optional[ThemeManager] = None,
        controller: Optional[ShellController] = None,
        vault: Optional[VoiceVault] = None,
        demo: bool = False,
        open_providers: bool = False,
        watchdog: Optional[UIWatchdog] = None,
        event_context: Optional[EventContext] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller or ShellController()
        self.theme_manager = theme_manager or ThemeManager()
        self._owns_vault = vault is None
        self.vault = vault or VoiceVault()
        self.event_context = event_context or EventContext()
        if event_context is None:
            self.event_context.load_from_prefs(self.theme_manager.prefs)

        self.vault_controller = VaultController(self.vault)
        self.apis_controller = APIsController(self.vault)
        self.voices_controller = VoicesController(self.vault)
        self.enrollment_controller = EnrollmentController(self.vault)
        self.roster_controller = RosterController(self.vault)
        self.stage3_controller = Stage3Controller(self.vault)
        self.demo = demo
        self._open_providers = open_providers
        self._last_vault_unlocked = self.vault.is_unlocked()
        self.stage1_tabs: Optional[QTabWidget] = None
        self._apis_page: Optional[QWidget] = None
        self._voices_page: Optional[QWidget] = None
        self._stage2_page: Optional[QWidget] = None
        self._stage3_page: Optional[QWidget] = None
        self._vault_dirty = False
        self.vault.add_listener(self._mark_vault_dirty)
        self.watchdog = watchdog or UIWatchdog(threshold_ms=50.0)
        self._tab_specs: Dict[int, TabSpec] = {}
        self._created_pages: Dict[int, QWidget] = {}
        self._demo_page: Optional[QWidget] = None
        self._geometry_saves = 0

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(get_cached_app_icon())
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
            self.tabs.addTab(host, spec.title.replace("&", "&&"))

        if self.demo:
            demo_idx = self.tabs.count()
            host = QWidget()
            host.setLayout(QVBoxLayout())
            host.layout().setContentsMargins(0, 0, 0, 0)
            self._tab_specs[demo_idx] = TabSpec("demo", "Q1 Demo", False, "Design system & budget proof")
            self.tabs.addTab(host, "Q1 Demo")

        self.toast = Toast(self)

        # Status-bar Vault indicator (Locked / Unlocked + auto-lock countdown)
        self.vault_status_btn = QPushButton("Vault: Not set up")
        self.vault_status_btn.setProperty("ssRole", "secondary")
        self.vault_status_btn.setFlat(True)
        self.vault_status_btn.clicked.connect(self._on_vault_status_clicked)
        self.statusBar().addPermanentWidget(self.vault_status_btn)
        self._vault_tick = QTimer(self)
        self._vault_tick.setInterval(1000)
        self._vault_tick.timeout.connect(self._refresh_vault_indicator)
        self._vault_tick.start()
        self._refresh_vault_indicator()

        self._build_menu()
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.theme_manager.theme_changed.connect(self._on_theme_changed)

        # Create initial visible page lazily
        if self.demo:
            self.tabs.setCurrentIndex(self.tabs.count() - 1)
        elif self._open_providers:
            self.open_providers_tab()
        else:
            stage2_idx = next((i for i, s in self._tab_specs.items() if s.key == "stage2"), 0)
            self.tabs.setCurrentIndex(stage2_idx)
            self._ensure_page_created(stage2_idx)

        # Optional startup reopen of last event (OFF by default)
        if not self.demo and self.event_context.reopen_last_event and self.event_context.recent_events:
            last_ev = self.event_context.recent_events[0]
            if last_ev and os.path.isdir(last_ev):
                self.event_context.set_current_event(last_ev, source="startup")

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

        # View (Theme + Text Size + Startup reopen)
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

        m_view.addSeparator()
        self.act_reopen_last = QAction("Reopen Last Event on Startup", self, checkable=True)
        self.act_reopen_last.setChecked(self.event_context.reopen_last_event)
        self.act_reopen_last.toggled.connect(lambda checked: setattr(self.event_context, "reopen_last_event", bool(checked)))
        m_view.addAction(self.act_reopen_last)

        # Vault menu
        m_vault = mb.addMenu("&Vault")
        act_unlock = QAction("&Unlock...", self)
        act_unlock.triggered.connect(self.open_unlock_dialog)
        m_vault.addAction(act_unlock)
        act_lock = QAction("&Lock", self)
        act_lock.triggered.connect(self.lock_vault)
        m_vault.addAction(act_lock)
        act_change = QAction("&Change Passphrase...", self)
        act_change.triggered.connect(self.open_change_passphrase_dialog)
        m_vault.addAction(act_change)
        act_init = QAction("&Set up Vault...", self)
        act_init.triggered.connect(self.open_initialize_dialog)
        m_vault.addAction(act_init)
        act_quarantine = QAction("&Quarantine Manager...", self)
        act_quarantine.triggered.connect(self.open_quarantine_dialog)
        m_vault.addAction(act_quarantine)
        act_totp = QAction("Set Up &2FA (TOTP)...", self)
        act_totp.triggered.connect(self.open_totp_setup_dialog)
        m_vault.addAction(act_totp)

        # Help
        m_help = mb.addMenu("&Help")
        act_about = QAction(f"&About {APP_NAME}...", self)
        act_about.triggered.connect(self.show_about_dialog)
        m_help.addAction(act_about)

    def _build_stage1_page(self, host: QWidget) -> QTabWidget:
        sub_tabs = QTabWidget(host)
        sub_tabs.setDocumentMode(True)
        sub_tabs.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        from .apis_view import APIsView
        from .voices_view import VoicesView

        apis_page = APIsView(
            self.apis_controller,
            on_unlock_requested=self.open_unlock_dialog,
            theme_mode=self.theme_manager.resolved_mode(),
            event_context=self.event_context,
            parent=sub_tabs,
        )
        voices_page = VoicesView(
            self.voices_controller,
            on_unlock_requested=self.open_unlock_dialog,
            on_enroll_requested=self.open_enrollment_dialog,
            on_global_roster_requested=self.open_global_roster_dialog,
            on_event_roster_requested=self.open_event_roster_dialog,
            on_quarantine_requested=self.open_quarantine_dialog,
            on_quarantine_person_requested=self.open_quarantine_person_dialog,
            on_totp_requested=self.open_totp_setup_dialog,
            on_change_passphrase_requested=self.open_change_passphrase_dialog,
            theme_mode=self.theme_manager.resolved_mode(),
            event_context=self.event_context,
            parent=sub_tabs,
        )
        sub_tabs.addTab(apis_page, "APIs")
        sub_tabs.addTab(voices_page, "Voices")
        sub_tabs.currentChanged.connect(self._on_stage1_subtab_changed)

        self.stage1_tabs = sub_tabs
        self._apis_page = apis_page
        self._voices_page = voices_page
        return sub_tabs

    def _on_stage1_subtab_changed(self, sub_idx: int) -> None:
        if (
            sub_idx != 0
            and self._apis_page is not None
            and hasattr(self._apis_page, "confirm_leave_if_dirty")
            and self._apis_page.has_unsaved_changes()
        ):
            if not self._apis_page.confirm_leave_if_dirty():
                if self.stage1_tabs is not None:
                    self.stage1_tabs.blockSignals(True)
                    self.stage1_tabs.setCurrentIndex(0)
                    self.stage1_tabs.blockSignals(False)
                return
        if sub_idx != 0 and self._apis_page is not None and hasattr(self._apis_page, "hide_preview"):
            self._apis_page.hide_preview()
        self._update_status()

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
            elif spec.key == "stage1":
                page = self._build_stage1_page(host)
            elif spec.key == "stage2":
                from .stage2_view import Stage2View
                page = Stage2View(
                    toast_cb=self.toast.show_message,
                    on_enroll_requested=self.open_enrollment_dialog,
                    event_context=self.event_context,
                    parent=host,
                )
                self._stage2_page = page
            elif spec.key == "stage3" and not self.demo:
                from .stage3_view import Stage3View
                page = Stage3View(
                    self.stage3_controller,
                    theme_mode=self.theme_manager.resolved_mode(),
                    on_vault_gate_blocked=self.prompt_vault_required_for_transcription,
                    on_manage_apis=self.open_providers_tab,
                    apis_controller=self.apis_controller,
                    event_context=self.event_context,
                    parent=host,
                )
                self._stage3_page = page
            else:
                page = StagePlaceholderPage(
                    spec.title, spec.subtitle, theme_mode=self.theme_manager.resolved_mode(), parent=host
                )
            host.layout().addWidget(page)
            self._created_pages[index] = page
        return page

    def _on_theme_changed(self, mode: str, _scale: float) -> None:
        self._update_status()
        for page in self._created_pages.values():
            if hasattr(page, "apply_theme"):
                page.apply_theme(mode)
        if self._apis_page is not None and hasattr(self._apis_page, "apply_theme"):
            self._apis_page.apply_theme(mode)
        if self._voices_page is not None and hasattr(self._voices_page, "apply_theme"):
            self._voices_page.apply_theme(mode)

    def _mark_vault_dirty(self) -> None:
        self._vault_dirty = True

    def open_providers_tab(self) -> None:
        """Open Stage 1: Setup -> APIs sub-tab."""
        s1_idx = next((i for i, s in self._tab_specs.items() if s.key == "stage1"), 0)
        self.tabs.setCurrentIndex(s1_idx)
        self._ensure_page_created(s1_idx)
        if self.stage1_tabs is not None:
            self.stage1_tabs.setCurrentIndex(0)
        if self._apis_page is not None and hasattr(self._apis_page, "refresh_lock_state"):
            self._apis_page.refresh_lock_state(prompt_pin_if_missing=False)

    def open_voices_tab(self) -> None:
        """Open Stage 1: Setup -> Voices sub-tab."""
        s1_idx = next((i for i, s in self._tab_specs.items() if s.key == "stage1"), 0)
        self.tabs.setCurrentIndex(s1_idx)
        self._ensure_page_created(s1_idx)
        if self.stage1_tabs is not None:
            self.stage1_tabs.setCurrentIndex(1)
        if self._voices_page is not None and hasattr(self._voices_page, "refresh_lock_state"):
            self._voices_page.refresh_lock_state()

    def _refresh_vault_indicator(self) -> None:
        snap = self.vault_controller.status_snapshot()
        self.vault_status_btn.setText(snap["label"])
        now_unlocked = bool(self.vault.is_unlocked())
        if self._vault_dirty or now_unlocked != self._last_vault_unlocked:
            self._vault_dirty = False
            self._last_vault_unlocked = now_unlocked
            if self._apis_page is not None and hasattr(self._apis_page, "refresh_lock_state"):
                self._apis_page.refresh_lock_state(prompt_pin_if_missing=False)
            if self._voices_page is not None and hasattr(self._voices_page, "refresh_lock_state"):
                self._voices_page.refresh_lock_state()

    def _on_vault_status_clicked(self) -> None:
        if not self.vault.is_initialized():
            self.open_initialize_dialog()
        elif self.vault.is_unlocked():
            self.lock_vault()
        else:
            self.open_unlock_dialog()

    def lock_vault(self) -> None:
        self.vault.lock()
        self._refresh_vault_indicator()
        self.toast.show_message("Voice Vault locked.")

    def open_unlock_dialog(self) -> None:
        dlg = UnlockVaultDialog(self.vault_controller, self)
        dlg.exec()
        if dlg.forgot_requested:
            fg = ForgotPassphraseDialog(self.vault_controller, self)
            fg.exec()
        self._refresh_vault_indicator()

    def open_initialize_dialog(self) -> None:
        dlg = InitializeVaultDialog(self.vault_controller, self)
        dlg.exec()
        self._refresh_vault_indicator()

    def open_change_passphrase_dialog(self) -> None:
        dlg = ChangePassphraseDialog(self.vault_controller, self)
        dlg.exec()
        self._refresh_vault_indicator()

    def open_global_roster_dialog(self) -> None:
        dlg = GlobalRosterDialog(self.roster_controller, parent=self)
        dlg.exec()

    def open_event_roster_dialog(self, event_id: str = "") -> None:
        if not self.vault.is_unlocked():
            self.open_unlock_dialog()
            if not self.vault.is_unlocked():
                return
        dlg = EventRosterDialog(
            self.roster_controller,
            event_id or "evt_default",
            parent=self,
            on_add_samples=self.open_enrollment_dialog,
        )
        dlg.exec()

    def open_quarantine_person_dialog(self, spk_id: str) -> None:
        if not self.vault.is_unlocked():
            self.open_unlock_dialog()
            if not self.vault.is_unlocked():
                return
        dlg = DestructiveConfirmationDialog(
            self.vault_controller,
            action_label="Quarantine Profile (24-Hour Hold)",
            parent=self,
        )
        if dlg.exec() == DestructiveConfirmationDialog.DialogCode.Accepted:
            self.toast.show_message("Protected quarantine flow completed — open Quarantine Manager to review.")
        self._refresh_vault_indicator()

    def open_quarantine_dialog(self) -> None:
        dlg = QuarantineManagerDialog(self.vault_controller, self)
        dlg.exec()
        self._refresh_vault_indicator()

    def open_totp_setup_dialog(self) -> None:
        if not self.vault.is_unlocked():
            self.open_unlock_dialog()
            if not self.vault.is_unlocked():
                return
        dlg = TOTPSetupDialog(self.vault_controller, self)
        dlg.exec()

    def prompt_vault_required_for_transcription(self, action: str = "starting transcription", needs_setup: bool = False) -> bool:
        dlg = VaultRequiredForTranscriptionDialog(
            self.vault_controller, action=action, needs_setup=needs_setup, parent=self
        )
        dlg.exec()
        if dlg.action_clicked:
            if needs_setup:
                self.open_initialize_dialog()
            else:
                self.open_unlock_dialog()
        self._refresh_vault_indicator()
        return self.vault.is_unlocked()

    def open_enrollment_dialog(self, existing_spk_id: Optional[str] = None) -> None:
        if not self.vault.is_initialized():
            self.open_initialize_dialog()
            if not self.vault.is_unlocked():
                return
        elif not self.vault.is_unlocked():
            self.open_unlock_dialog()
            if not self.vault.is_unlocked():
                return
        dlg = VoiceProfileEnrollmentDialog(
            self.enrollment_controller,
            self,
            existing_spk_id=existing_spk_id,
        )
        dlg.exec()
        self._refresh_vault_indicator()

    def _on_tab_changed(self, index: int) -> None:
        spec_now = self._tab_specs.get(index)
        s1_idx = next((i for i, s in self._tab_specs.items() if s.key == "stage1"), -1)
        if (
            self._apis_page is not None
            and hasattr(self._apis_page, "confirm_leave_if_dirty")
            and self._apis_page.has_unsaved_changes()
            and (not spec_now or spec_now.key != "stage1")
        ):
            if not self._apis_page.confirm_leave_if_dirty():
                self.tabs.blockSignals(True)
                self.tabs.setCurrentIndex(s1_idx)
                self.tabs.blockSignals(False)
                return
        if self._apis_page is not None and hasattr(self._apis_page, "hide_preview"):
            if not spec_now or spec_now.key != "stage1":
                self._apis_page.hide_preview()
        with self.watchdog.measure(f"tab_switch:{index}"):
            self._ensure_page_created(index)
            self._update_status()

    def _update_status(self) -> None:
        spec = self._tab_specs.get(self.tabs.currentIndex())
        key = spec.key if spec else "stage2"
        if key == "stage1" and self.stage1_tabs is not None:
            sub = "APIs" if self.stage1_tabs.currentIndex() == 0 else "Voices"
            msg = f"View: Stage 1: Setup → {sub}  |  Theme: {self.theme_manager.resolved_mode().capitalize()}  |  Text: {int(round(self.theme_manager.text_scale * 100))}%"
            self.statusBar().showMessage(msg)
            return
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
        if (
            self._apis_page is not None
            and hasattr(self._apis_page, "confirm_leave_if_dirty")
            and not self._apis_page.confirm_leave_if_dirty()
        ):
            event.ignore()
            return
        self._vault_tick.stop()
        # Save window state + recent events + model modes ONCE on close.
        is_max = bool(self.windowState() & Qt.WindowState.WindowMaximized)
        geom = self.normalGeometry() if is_max else self.geometry()
        payload = self.controller.build_save_payload(geom.x(), geom.y(), geom.width(), geom.height(), is_max)
        payload.update(self.event_context.to_prefs_payload())
        self.theme_manager.save_prefs(payload)
        self._geometry_saves += 1
        if self._demo_page is not None:
            self._demo_page.close()
        if self._owns_vault:
            try:
                self.vault.close()
            except Exception:
                pass
        super().closeEvent(event)
