"""
gui_qt/views/apis_view.py

Phase AP + Task A — Dedicated "APIs" tab (first tab before Stage 2 in Qt main window).
Includes explicit per-provider Save / Cancel edit flow:
  - Add key / Replace key reveals the masked SecureKeyLineEdit + Save/Cancel.
  - Nothing is written to the vault until Save is pressed (no premature audit logs).
  - Any edit (key, allow-audio switch, regional endpoint) marks card "Unsaved changes"
    and enables Save / Cancel; clean state keeps both disabled.
  - Save runs in AsyncTask with "Saving..." state & no double submit, clears key field
    and matching clipboard, shows "Saved HH:MM" briefly, and auto-runs free key Test.
  - Cancel restores saved values, clears typed key, never touches the clipboard.
  - Enter in key field = Save; Esc = Cancel.
  - Navigation / card-switch / close guard shows Save / Discard / Stay prompt.
  - Vault lock (manual, auto-lock, screen lock) discards all unsaved edits (incl. any
    typed key text), hides preview, restores WDA_NONE, and shows:
    "Vault locked - unsaved changes discarded".
  - Fallback order & default-for-new-events panel has its own Save / Cancel.
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QEvent, QThreadPool, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QKeyEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from scribe_core.stt_providers import AvailabilityResult, AvailabilityStatus, LOCAL_FALLBACK_MODEL_ID

from ..controllers.apis_controller import APIsController, EventAssignmentRow, ProviderCardData
from ..theme.display_affinity import set_window_capture_excluded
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

PREVIEW_AUTO_HIDE_MS = 10_000
SAVED_BADGE_HIDE_MS = 4_000


def _badge_kind_for_status(status: str) -> str:
    if status == AvailabilityStatus.AVAILABLE:
        return "success"
    if status in (
        AvailabilityStatus.INVALID_KEY,
        AvailabilityStatus.NOT_AVAILABLE,
        AvailabilityStatus.QUOTA_EXCEEDED,
        AvailabilityStatus.OFFLINE,
        AvailabilityStatus.SERVER_ERROR,
        AvailabilityStatus.RETIRED,
        AvailabilityStatus.NO_WORD_TIMESTAMPS,
    ):
        return "error"
    if status in (
        AvailabilityStatus.RATE_LIMITED,
        AvailabilityStatus.TIMEOUT,
        AvailabilityStatus.NEEDS_API_KEY,
        AvailabilityStatus.CONSENT_REQUIRED,
    ):
        return "warn"
    return "neutral"


class SecureKeyLineEdit(QLineEdit):
    """Password input allowing paste (stripped) while blocking copy, cut, drag-out, and context menu."""

    def __init__(
        self,
        placeholder: str = "",
        on_enter: Optional[Callable[[], None]] = None,
        on_escape: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._on_enter = on_enter
        self._on_escape = on_escape
        self.setEchoMode(QLineEdit.EchoMode.Password)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.setDragEnabled(False)
        self.setPlaceholderText(placeholder)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        mods = event.modifiers()
        key = event.key()
        if (mods & Qt.KeyboardModifier.ControlModifier) and key in (
            Qt.Key.Key_C,
            Qt.Key.Key_X,
            Qt.Key.Key_Insert,
        ):
            event.accept()
            return
        if (mods & Qt.KeyboardModifier.ShiftModifier) and key == Qt.Key.Key_Delete:
            event.accept()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._on_enter is not None:
            self._on_enter()
            event.accept()
            return
        if key == Qt.Key.Key_Escape and self._on_escape is not None:
            self._on_escape()
            event.accept()
            return
        super().keyPressEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def copy(self) -> None:
        pass

    def cut(self) -> None:
        pass


class PinSetupDialog(QDialog):
    """6-digit PIN setup + confirm dialog (first time APIs tab opens unlocked)."""

    def __init__(self, controller: APIsController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.pin_created = False

        self.setWindowTitle("Set 6-Digit Preview PIN")
        self.setMinimumSize(440, 310)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SPACE["lg"], SPACE["md"], SPACE["lg"], SPACE["md"])
        lay.setSpacing(SPACE["sm"])

        lay.addWidget(SectionHeader("Create a 6-digit Preview PIN", "Protects the temporary first-2 / last-4 key preview inside your vault."))
        note = QLabel("Stored as an Argon2id hash with its own salt inside the vault. Note: a phone camera can't be stopped, and lost API keys must be re-created at the provider.")
        note.setWordWrap(True)
        note.setProperty("ssRole", "hint")
        lay.addWidget(note)

        self.pin1 = SecureKeyLineEdit("Enter 6 digits (0-9)")
        self.pin1.setMaxLength(6)
        self.pin2 = SecureKeyLineEdit("Confirm 6 digits")
        self.pin2.setMaxLength(6)
        lay.addWidget(QLabel("New 6-digit PIN:"))
        lay.addWidget(self.pin1)
        lay.addWidget(QLabel("Confirm PIN:"))
        lay.addWidget(self.pin2)

        self.msg = Banner("Enter the same 6-digit PIN twice.", "info")
        self.msg.setMinimumHeight(40)
        lay.addWidget(self.msg)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("Set PIN")
        btns.accepted.connect(self._submit)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def _submit(self) -> None:
        p1 = self.pin1.text().strip()
        p2 = self.pin2.text().strip()
        if p1 != p2:
            self.msg.set_message("PINs do not match.", "error")
            return
        ok, err = self.controller.zone.set_pin(p1)
        self.pin1.clear()
        self.pin2.clear()
        if ok:
            self.pin_created = True
            self.accept()
        else:
            self.msg.set_message(err, "error")


class PinEntryDialog(QDialog):
    """PIN prompt shown every time the user clicks 'Show preview' (never cached)."""

    def __init__(self, provider_name: str, lockout_sec: int = 0, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Enter PIN — {provider_name}")
        self.setMinimumSize(400, 240)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SPACE["lg"], SPACE["md"], SPACE["lg"], SPACE["md"])
        lay.setSpacing(SPACE["sm"])

        lay.addWidget(SectionHeader("Verify 6-digit Preview PIN", f"Shows at most 6 characters for {provider_name} for 10 seconds."))
        self.pin_edit = SecureKeyLineEdit("6-digit PIN")
        self.pin_edit.setMaxLength(6)
        lay.addWidget(self.pin_edit)

        if lockout_sec > 0:
            mins = max(1, (lockout_sec + 59) // 60)
            self.msg = Banner(f"Preview locked. Try again in {mins} min ({lockout_sec} s).", "error")
        else:
            self.msg = Banner("Note: a phone camera can't be stopped. 5 wrong PINs lock preview for 15 minutes.", "info")
        self.msg.setMinimumHeight(40)
        lay.addWidget(self.msg)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("Verify")
        if lockout_sec > 0:
            btns.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def take_pin(self) -> str:
        val = self.pin_edit.text().strip()
        self.pin_edit.clear()
        return val


class APIsView(QWidget):
    """Dedicated vault-gated API & Providers management screen with explicit Save/Cancel."""

    def __init__(
        self,
        controller: APIsController,
        on_unlock_requested: Optional[Callable[[], None]] = None,
        on_providers_changed: Optional[Callable[[], None]] = None,
        theme_mode: str = "light",
        auto_test_after_save: bool = True,
        event_context=None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._on_unlock_requested = on_unlock_requested
        self._on_providers_changed = on_providers_changed
        self._theme_mode = theme_mode
        self._auto_test_after_save = auto_test_after_save
        self.event_context = event_context
        self._pool = QThreadPool.globalInstance()
        self._tasks: List[AsyncTask] = []
        self._preview_provider: Optional[str] = None
        self._preview_labels: Dict[str, QLabel] = {}
        self._card_map: Dict[str, dict] = {}
        self._event_rows: List[EventAssignmentRow] = []
        self._saved_default_model: str = ""
        self._saved_fallback_order: List[str] = []
        self._fb_saving: bool = False
        self._lock_notice_text: str = ""

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(PREVIEW_AUTO_HIDE_MS)
        self._preview_timer.timeout.connect(self.hide_preview)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(60_000)
        self._refresh_timer.timeout.connect(lambda: self.check_all_async(force=False))

        self._root_lay = QVBoxLayout(self)
        self._root_lay.setContentsMargins(0, 0, 0, 0)

        # Locked state page
        self._locked_wrap = QWidget()
        self._locked_wrap.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._locked_wrap.setAutoFillBackground(True)
        lk_lay = QVBoxLayout(self._locked_wrap)
        lk_lay.setContentsMargins(SPACE["lg"], SPACE["lg"], SPACE["lg"], SPACE["lg"])
        self.locked_notice_banner = Banner("", "warn")
        self.locked_notice_banner.setMinimumHeight(40)
        self.locked_notice_banner.hide()
        lk_lay.addWidget(self.locked_notice_banner)
        self.locked_empty = EmptyState(
            title="Vault is locked",
            description="API keys, consent settings, and event assignments are protected inside your Voice Vault. Unlock the vault to manage providers.",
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
        self._root_lay.addWidget(self._locked_wrap)

        # Unlocked state page (scrollable)
        self._unlocked_scroll = QScrollArea()
        self._unlocked_scroll.setWidgetResizable(True)
        self._unlocked_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._unlocked_body = QWidget()
        self._body_lay = QVBoxLayout(self._unlocked_body)
        self._body_lay.setContentsMargins(SPACE["lg"], SPACE["md"], SPACE["lg"], SPACE["md"])
        self._body_lay.setSpacing(SPACE["sm"])
        self._unlocked_scroll.setWidget(self._unlocked_body)
        self._root_lay.addWidget(self._unlocked_scroll)

        self._build_unlocked_ui()
        self.refresh_lock_state(prompt_pin_if_missing=False)

    def _build_unlocked_ui(self) -> None:
        hdr = Card(padding=SPACE["md"])
        hdr.body_layout.addWidget(
            SectionHeader(
                "API & Providers",
                "Changes on each card require pressing Save. Keys live encrypted inside your Voice Vault. Lost keys must be re-created at the provider. Note: a phone camera can't be stopped.",
            )
        )
        bar = QHBoxLayout()
        self.btn_check_all = PrimaryButton("Check all")
        self.btn_check_all.clicked.connect(lambda: self.check_all_async(force=True))
        self.last_checked_label = QLabel("Last checked: —")
        self.last_checked_label.setProperty("ssRole", "hint")
        self.btn_change_pin = SecondaryButton("Change PIN…")
        self.btn_change_pin.clicked.connect(self._on_change_pin)
        self.btn_scan_events = SecondaryButton("Scan Events")
        self.btn_scan_events.clicked.connect(self.scan_events_async)
        bar.addWidget(self.btn_check_all)
        bar.addWidget(self.last_checked_label)
        bar.addStretch(1)
        bar.addWidget(self.btn_change_pin)
        bar.addWidget(self.btn_scan_events)
        hdr.body_layout.addLayout(bar)

        legend = QLabel("Status legend: Available (ms) · Needs API key · Invalid key (401) · Not available · Quota/billing · Rate limited · Offline · Timeout/cold start · Server error · Retired · No word timestamps · Audio sharing OFF")
        legend.setWordWrap(True)
        legend.setProperty("ssRole", "hint")
        hdr.body_layout.addWidget(legend)
        self._body_lay.addWidget(hdr)

        self.banner = Banner("Ready. Nothing is written to the vault until you press Save on a card.", "info")
        self.banner.setMinimumHeight(40)
        self._body_lay.addWidget(self.banner)

        # Provider cards container
        self._cards_container = QVBoxLayout()
        self._cards_container.setSpacing(SPACE["sm"])
        self._body_lay.addLayout(self._cards_container)

        # Default model + Fallback order panel (own Save / Cancel)
        fb_card = Card(padding=SPACE["md"])
        fb_hdr = QHBoxLayout()
        fb_hdr.addWidget(SectionHeader("Default Model & Fallback Order", "Restricted to allowed providers only. Always ends with Local Whisper (offline)."))
        self.fb_state_badge = Badge("", "warn")
        self.fb_state_badge.hide()
        fb_hdr.addWidget(self.fb_state_badge)
        fb_card.body_layout.addLayout(fb_hdr)

        def_row = QHBoxLayout()
        def_row.addWidget(QLabel("Default provider/model for new events:"))
        self.default_model_combo = QComboBox()
        self.default_model_combo.currentIndexChanged.connect(lambda _i: self._update_fb_dirty_ui())
        def_row.addWidget(self.default_model_combo, 1)
        fb_card.body_layout.addLayout(def_row)

        self.fb_list = QListWidget()
        self.fb_list.setMaximumHeight(110)
        fb_card.body_layout.addWidget(self.fb_list)

        fb_btns = QHBoxLayout()
        self.fb_add_combo = QComboBox()
        btn_fb_add = SecondaryButton("Add Allowed")
        btn_fb_add.clicked.connect(self._on_fb_add)
        btn_fb_up = SecondaryButton("Up")
        btn_fb_up.clicked.connect(lambda: self._on_fb_move(-1))
        btn_fb_down = SecondaryButton("Down")
        btn_fb_down.clicked.connect(lambda: self._on_fb_move(1))
        btn_fb_rm = SecondaryButton("Remove")
        btn_fb_rm.clicked.connect(self._on_fb_remove)
        self.btn_fb_save = PrimaryButton("Save")
        self.btn_fb_save.setEnabled(False)
        self.btn_fb_save.clicked.connect(self._on_fb_save)
        self.btn_fb_cancel = SecondaryButton("Cancel")
        self.btn_fb_cancel.setEnabled(False)
        self.btn_fb_cancel.clicked.connect(self._on_fb_cancel)
        fb_btns.addWidget(self.fb_add_combo, 1)
        fb_btns.addWidget(btn_fb_add)
        fb_btns.addWidget(btn_fb_up)
        fb_btns.addWidget(btn_fb_down)
        fb_btns.addWidget(btn_fb_rm)
        fb_btns.addWidget(self.btn_fb_cancel)
        fb_btns.addWidget(self.btn_fb_save)
        fb_card.body_layout.addLayout(fb_btns)
        self._body_lay.addWidget(fb_card)

        # Event Assignment Table (Change dialog already has OK/Cancel)
        ev_card = Card(padding=SPACE["md"])
        ev_card.body_layout.addWidget(
            SectionHeader(
                "Event Provider Assignment",
                "Stored inside each event's manifest.json as names only (never API keys).",
            )
        )
        self.events_table = QTableWidget(0, 5)
        self.events_table.setHorizontalHeaderLabels(["Event", "Primary provider / model", "Fallback order", "Status", "Action"])
        self.events_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.events_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.events_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.events_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.events_table.setMinimumHeight(200)
        ev_card.body_layout.addWidget(self.events_table)
        self._body_lay.addWidget(ev_card)

    def _clear_cards(self) -> None:
        self._card_map.clear()
        self._preview_labels.clear()
        while self._cards_container.count():
            item = self._cards_container.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()

    def _rebuild_cards(self) -> None:
        self._clear_cards()
        if not self.controller.is_vault_unlocked():
            return
        for cdata in self.controller.build_provider_cards():
            card = self._build_one_provider_card(cdata)
            self._cards_container.addWidget(card)
        self._reload_fb_panel()

    def _reload_fb_panel(self) -> None:
        self._saved_default_model = self.controller.get_default_model()
        self._saved_fallback_order = list(self.controller.get_fallback_order())
        self.default_model_combo.blockSignals(True)
        self.default_model_combo.clear()
        for qid, label in self.controller.list_selectable_models():
            self.default_model_combo.addItem(label, qid)
        idx = self.default_model_combo.findData(self._saved_default_model)
        if idx >= 0:
            self.default_model_combo.setCurrentIndex(idx)
        self.default_model_combo.blockSignals(False)

        self.fb_add_combo.clear()
        for qid, label in self.controller.list_selectable_models():
            if not qid.startswith("whisper-"):
                self.fb_add_combo.addItem(label, qid)
        self._render_fb_list(self._saved_fallback_order)
        self._update_fb_dirty_ui()

    def _render_fb_list(self, order: List[str]) -> None:
        self.fb_list.clear()
        for qid in order:
            suffix = " (offline, always final)" if qid == LOCAL_FALLBACK_MODEL_ID else ""
            self.fb_list.addItem(f"{qid}{suffix}")

    def _current_fb_ids(self) -> List[str]:
        return [
            self.fb_list.item(i).text().split(" (", 1)[0].strip()
            for i in range(self.fb_list.count())
        ]

    def _is_fb_dirty(self) -> bool:
        if not self.controller.is_vault_unlocked():
            return False
        curr_def = str(self.default_model_combo.currentData() or "")
        return self.controller.is_fallback_dirty(
            self._saved_default_model,
            self._saved_fallback_order,
            curr_def,
            self._current_fb_ids(),
        )

    def _update_fb_dirty_ui(self) -> None:
        dirty = self._is_fb_dirty()
        self.btn_fb_save.setEnabled(dirty and not self._fb_saving)
        self.btn_fb_cancel.setEnabled(dirty and not self._fb_saving)
        if self._fb_saving:
            self.fb_state_badge.setText("Saving...")
            self.fb_state_badge.set_kind("neutral")
            self.fb_state_badge.show()
        elif dirty:
            self.fb_state_badge.setText("Unsaved changes")
            self.fb_state_badge.set_kind("warn")
            self.fb_state_badge.show()
        else:
            self.fb_state_badge.hide()

    def _build_one_provider_card(self, c: ProviderCardData) -> Card:
        card = Card(padding=SPACE["md"])
        pid = c.provider_id

        top = QHBoxLayout()
        title = QLabel(c.display_name)
        title.setProperty("ssRole", "sectionTitle")
        top.addWidget(title)

        src_kind = "success" if c.key_source == "vault" else ("warn" if c.key_source in ("env", "dpapi") else "neutral")
        if c.is_local:
            src_kind = "success"
        src_badge = Badge("Offline (no key)" if c.is_local else c.key_source_label, src_kind)
        top.addWidget(src_badge)

        st_badge = Badge(c.status_label, _badge_kind_for_status(c.status))
        st_badge.setToolTip(c.status_reason)
        top.addWidget(st_badge)

        edit_badge = Badge("", "warn")
        edit_badge.hide()
        top.addWidget(edit_badge)

        price_lbl = QLabel(c.price_range_label)
        price_lbl.setProperty("ssRole", "hint")
        top.addWidget(price_lbl)
        top.addStretch(1)

        consent: Optional[QCheckBox] = None
        ep_combo: Optional[QComboBox] = None
        if not c.is_local:
            consent = QCheckBox("Allow sending audio to this provider")
            consent.setChecked(c.allowed)
            consent.toggled.connect(lambda _ch, p=pid: self._update_card_dirty(p))
            top.addWidget(consent)
        card.body_layout.addLayout(top)

        if not c.is_local:
            priv_row = QHBoxLayout()
            note_txt = f"Sent: audio chunks only (no names, embeddings, or metadata). {c.data_retention_note}"
            if c.key_source == "env":
                note_txt += "  Warning: a key in .env can be read without the vault or PIN — delete it after importing."
            priv_lbl = QLabel(note_txt)
            priv_lbl.setWordWrap(True)
            priv_lbl.setProperty("ssRole", "hint")
            priv_row.addWidget(priv_lbl, 1)
            if c.data_retention_url:
                btn_ret = SecondaryButton("Data policy")
                btn_ret.clicked.connect(lambda _=False, u=c.data_retention_url: QDesktopServices.openUrl(QUrl(u)))
                priv_row.addWidget(btn_ret)
            card.body_layout.addLayout(priv_row)

            # Action bar (Add/Replace reveals entry field; Save/Cancel disabled until dirty)
            arow = QHBoxLayout()
            btn_edit_key = SecondaryButton("Replace key" if c.has_vault_key else "Add key")
            btn_edit_key.clicked.connect(lambda _=False, p=pid: self._begin_key_edit(p))
            btn_remove = DangerButton("Remove")
            btn_remove.setEnabled(c.has_vault_key)
            btn_remove.clicked.connect(lambda _=False, p=pid, n=c.display_name: self._on_remove_key(p, n))
            btn_test = SecondaryButton("Test")
            btn_test.clicked.connect(lambda _=False, p=pid, dg=c.is_grpc: self._on_test_provider(p, deep=dg))
            btn_prev = SecondaryButton("Show preview (PIN)")
            btn_prev.setEnabled(c.key_source != "none")
            btn_prev.clicked.connect(lambda _=False, p=pid, n=c.display_name: self._on_show_preview(p, n))
            arow.addWidget(btn_edit_key)
            arow.addWidget(btn_remove)
            arow.addWidget(btn_test)
            arow.addWidget(btn_prev)
            if c.can_import:
                btn_imp = SecondaryButton("Import into vault")
                btn_imp.clicked.connect(lambda _=False, p=pid: self._on_import_fallback(p))
                arow.addWidget(btn_imp)
            arow.addStretch(1)
            btn_cancel = SecondaryButton("Cancel")
            btn_cancel.setEnabled(False)
            btn_cancel.clicked.connect(lambda _=False, p=pid: self._on_card_cancel(p))
            btn_save = PrimaryButton("Save")
            btn_save.setEnabled(False)
            btn_save.clicked.connect(lambda _=False, p=pid: self._on_card_save(p))
            arow.addWidget(btn_cancel)
            arow.addWidget(btn_save)
            card.body_layout.addLayout(arow)

            # Collapsible key entry row (hidden until Add/Replace key is clicked)
            key_row_wrap = QWidget()
            klay = QHBoxLayout(key_row_wrap)
            klay.setContentsMargins(0, 0, 0, 0)
            key_edit = SecureKeyLineEdit(
                f"Paste {c.display_name} API key (Enter = Save, Esc = Cancel)",
                on_enter=lambda p=pid: self._on_card_save(p),
                on_escape=lambda p=pid: self._on_card_cancel(p),
            )
            key_edit.textChanged.connect(lambda _t, p=pid: self._update_card_dirty(p))
            klay.addWidget(QLabel("New API key:"))
            klay.addWidget(key_edit, 1)
            key_row_wrap.hide()
            card.body_layout.addWidget(key_row_wrap)

            # Optional Deepgram India regional endpoint selector (saved ONLY on Save)
            if pid == "deepgram":
                erow = QHBoxLayout()
                erow.addWidget(QLabel("Region endpoint:"))
                ep_combo = QComboBox()
                ep_combo.addItem("Global (https://api.deepgram.com/v1)", "https://api.deepgram.com/v1")
                ep_combo.addItem("India — Hyderabad (https://api.in.deepgram.com/v1)", "https://api.in.deepgram.com/v1")
                eidx = ep_combo.findData(c.endpoint)
                if eidx >= 0:
                    ep_combo.setCurrentIndex(eidx)
                ep_combo.currentIndexChanged.connect(lambda _i, p=pid: self._update_card_dirty(p))
                erow.addWidget(ep_combo, 1)
                erow.addStretch(1)
                card.body_layout.addLayout(erow)

            prev_lbl = QLabel("")
            prev_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            prev_lbl.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
            prev_lbl.setProperty("ssRole", "code")
            prev_lbl.hide()
            card.body_layout.addWidget(prev_lbl)
            self._preview_labels[pid] = prev_lbl

            self._card_map[pid] = {
                "card": card,
                "status_badge": st_badge,
                "src_badge": src_badge,
                "edit_badge": edit_badge,
                "consent": consent,
                "ep_combo": ep_combo,
                "key_row_wrap": key_row_wrap,
                "key_edit": key_edit,
                "btn_edit_key": btn_edit_key,
                "btn_save": btn_save,
                "btn_cancel": btn_cancel,
                "btn_remove": btn_remove,
                "btn_test": btn_test,
                "btn_prev": btn_prev,
                "saved_allowed": bool(c.allowed),
                "saved_endpoint": str(c.endpoint or ""),
                "key_editor_open": False,
                "saving": False,
                "dirty": False,
            }
        else:
            self._card_map[pid] = {"card": card, "status_badge": st_badge, "dirty": False, "saving": False}

        if c.models:
            m_txt = "Models: " + " · ".join(
                f"{m['id']}" + (" (no word timestamps)" if not m["supports_word_timestamps"] else "")
                for m in c.models[:6]
            )
            ml = QLabel(m_txt)
            ml.setWordWrap(True)
            ml.setProperty("ssRole", "hint")
            card.body_layout.addWidget(ml)

        return card

    # -- Per-card explicit Save / Cancel flow --
    def _dirty_card_ids(self) -> List[str]:
        return [pid for pid, st in self._card_map.items() if st.get("dirty")]

    def has_unsaved_changes(self) -> bool:
        return bool(self._dirty_card_ids()) or self._is_fb_dirty()

    def _begin_key_edit(self, provider_id: str) -> None:
        # Guard switching card edits when another card has unsaved changes
        other_dirty = [p for p in self._dirty_card_ids() if p != provider_id]
        if other_dirty:
            choice = self._prompt_unsaved_choice(f"You have unsaved changes on {', '.join(other_dirty)}.")
            if choice == "stay":
                return
            if choice == "save":
                for p in other_dirty:
                    self._on_card_save(p)
                return
            if choice == "discard":
                for p in other_dirty:
                    self._on_card_cancel(p)

        st = self._card_map.get(provider_id)
        if not st or st.get("saving"):
            return
        st["key_editor_open"] = True
        st["key_row_wrap"].show()
        st["key_edit"].setFocus()
        self._update_card_dirty(provider_id)

    def _update_card_dirty(self, provider_id: str) -> None:
        st = self._card_map.get(provider_id)
        if not st or "btn_save" not in st:
            return
        if st.get("saving"):
            st["btn_save"].setEnabled(False)
            st["btn_cancel"].setEnabled(False)
            return
        curr_key = st["key_edit"].text()
        curr_allowed = bool(st["consent"].isChecked()) if st.get("consent") is not None else True
        curr_ep = str(st["ep_combo"].currentData() or "") if st.get("ep_combo") is not None else ""
        dirty = self.controller.is_card_dirty(
            st["saved_allowed"],
            st["saved_endpoint"],
            curr_key,
            curr_allowed,
            curr_ep,
        ) or bool(st.get("key_editor_open"))
        st["dirty"] = dirty
        st["btn_save"].setEnabled(dirty)
        st["btn_cancel"].setEnabled(dirty)
        if dirty:
            st["edit_badge"].setText("Unsaved changes")
            st["edit_badge"].set_kind("warn")
            st["edit_badge"].show()
        elif not st["edit_badge"].text().startswith("Saved "):
            st["edit_badge"].hide()

    def _on_card_save(self, provider_id: str) -> Optional[AsyncTask]:
        st = self._card_map.get(provider_id)
        if not st or st.get("saving") or not self.controller.is_vault_unlocked():
            return None
        raw_key = st["key_edit"].text()
        clean_key = raw_key.strip()
        curr_allowed = bool(st["consent"].isChecked()) if st.get("consent") is not None else True
        curr_ep = str(st["ep_combo"].currentData() or "") if st.get("ep_combo") is not None else ""
        meta_changed = (curr_allowed != st["saved_allowed"]) or (curr_ep.rstrip("/") != st["saved_endpoint"].rstrip("/"))

        if st.get("key_editor_open") and not clean_key and not meta_changed:
            self.banner.set_message("Enter a non-empty API key before saving.", "warn")
            return None

        # Enter Saving... state (no double submit)
        st["saving"] = True
        st["btn_save"].setEnabled(False)
        st["btn_save"].setText("Saving...")
        st["btn_cancel"].setEnabled(False)
        st["edit_badge"].setText("Saving...")
        st["edit_badge"].set_kind("neutral")
        st["edit_badge"].show()

        task = AsyncTask(
            self.controller.worker_save_provider_changes,
            provider_id,
            clean_key,
            curr_allowed,
            curr_ep,
            st["saved_allowed"],
            st["saved_endpoint"],
            bool(st.get("key_editor_open")),
            token=CancellationToken(),
        )
        task.signals.result.connect(lambda res, p=provider_id, rk=clean_key, al=curr_allowed, ep=curr_ep: self._on_card_save_done(p, res, rk, al, ep))
        task.signals.error.connect(lambda msg, p=provider_id: self._on_card_save_error(p, msg))
        self._tasks.append(task)
        self._pool.start(task)
        return task

    def _on_card_save_done(self, provider_id: str, res, saved_key_text: str, new_allowed: bool, new_ep: str) -> None:
        ok, msg, key_saved = res
        st = self._card_map.get(provider_id)
        if not st:
            return
        st["saving"] = False
        st["btn_save"].setText("Save")
        if not ok:
            self.banner.set_message(msg, "error")
            self._update_card_dirty(provider_id)
            return

        # Clear key field immediately & clear clipboard ONLY if clipboard still equals saved key
        st["key_edit"].clear()
        st["key_row_wrap"].hide()
        st["key_editor_open"] = False
        if key_saved and saved_key_text:
            cb = QApplication.clipboard()
            if cb is not None and cb.text().strip() == saved_key_text:
                cb.clear()
            st["src_badge"].setText("In vault (protected)")
            st["src_badge"].set_kind("success")
            st["btn_edit_key"].setText("Replace key")
            st["btn_remove"].setEnabled(True)
            st["btn_prev"].setEnabled(True)

        st["saved_allowed"] = bool(new_allowed)
        st["saved_endpoint"] = str(new_ep or "")
        st["dirty"] = False
        st["btn_save"].setEnabled(False)
        st["btn_cancel"].setEnabled(False)

        stamp = datetime.now().strftime("%H:%M")
        st["edit_badge"].setText(f"Saved {stamp}")
        st["edit_badge"].set_kind("success")
        st["edit_badge"].show()
        self.banner.set_message(f"Saved {provider_id} at {stamp}.", "success")

        QTimer.singleShot(
            SAVED_BADGE_HIDE_MS,
            lambda p=provider_id: self._hide_saved_badge(p),
        )
        self._reload_fb_panel()
        if self._on_providers_changed is not None:
            self._on_providers_changed()

        # Auto-run free key test when a key was saved
        if key_saved and self._auto_test_after_save:
            self._on_test_provider(provider_id, deep=False)

    def _on_card_save_error(self, provider_id: str, msg: str) -> None:
        st = self._card_map.get(provider_id)
        if st:
            st["saving"] = False
            st["btn_save"].setText("Save")
            self._update_card_dirty(provider_id)
        self.banner.set_message(msg, "error")

    def _hide_saved_badge(self, provider_id: str) -> None:
        try:
            st = self._card_map.get(provider_id)
            badge = st.get("edit_badge") if st else None
            if badge is not None and not st.get("dirty") and not st.get("saving") and badge.text().startswith("Saved "):
                badge.hide()
        except RuntimeError:
            # Widget already destroyed after closing dialog/tab
            pass

    def _on_card_cancel(self, provider_id: str) -> None:
        """Restore saved values, clear typed key, NEVER touch clipboard."""
        st = self._card_map.get(provider_id)
        if not st or "btn_cancel" not in st:
            return
        st["key_edit"].blockSignals(True)
        st["key_edit"].clear()
        st["key_edit"].blockSignals(False)
        st["key_row_wrap"].hide()
        st["key_editor_open"] = False
        if st.get("consent") is not None:
            st["consent"].blockSignals(True)
            st["consent"].setChecked(st["saved_allowed"])
            st["consent"].blockSignals(False)
        if st.get("ep_combo") is not None:
            st["ep_combo"].blockSignals(True)
            idx = st["ep_combo"].findData(st["saved_endpoint"])
            if idx >= 0:
                st["ep_combo"].setCurrentIndex(idx)
            st["ep_combo"].blockSignals(False)
        st["dirty"] = False
        st["btn_save"].setEnabled(False)
        st["btn_cancel"].setEnabled(False)
        st["edit_badge"].hide()
        self.banner.set_message(f"Discarded unsaved changes for {provider_id}.", "info")

    # -- Fallback panel Save / Cancel --
    def _on_fb_add(self) -> None:
        qid = str(self.fb_add_combo.currentData() or "").strip()
        if not qid:
            return
        order = self._current_fb_ids()
        if qid not in order:
            order.insert(max(0, len(order) - 1), qid)
            self._render_fb_list(order)
            self._update_fb_dirty_ui()

    def _on_fb_move(self, delta: int) -> None:
        row = self.fb_list.currentRow()
        if row < 0:
            return
        order = self._current_fb_ids()
        if order[row] == LOCAL_FALLBACK_MODEL_ID:
            return
        new_row = max(0, min(len(order) - 2, row + delta))
        if new_row == row:
            return
        item = order.pop(row)
        order.insert(new_row, item)
        self._render_fb_list(order)
        self.fb_list.setCurrentRow(new_row)
        self._update_fb_dirty_ui()

    def _on_fb_remove(self) -> None:
        row = self.fb_list.currentRow()
        if row < 0:
            return
        order = self._current_fb_ids()
        if order[row] == LOCAL_FALLBACK_MODEL_ID:
            return
        order.pop(row)
        self._render_fb_list(order)
        self._update_fb_dirty_ui()

    def _on_fb_save(self) -> Optional[AsyncTask]:
        if self._fb_saving or not self.controller.is_vault_unlocked():
            return None
        curr_def = str(self.default_model_combo.currentData() or LOCAL_FALLBACK_MODEL_ID)
        curr_fb = self._current_fb_ids()
        self._fb_saving = True
        self._update_fb_dirty_ui()
        task = AsyncTask(self.controller.worker_save_fallback_settings, curr_def, curr_fb, token=CancellationToken())
        task.signals.result.connect(lambda res, d=curr_def, f=curr_fb: self._on_fb_save_done(res, d, f))
        task.signals.error.connect(lambda msg: (setattr(self, "_fb_saving", False), self._update_fb_dirty_ui(), self.banner.set_message(msg, "error")))
        self._tasks.append(task)
        self._pool.start(task)
        return task

    def _on_fb_save_done(self, res, saved_def: str, saved_fb: List[str]) -> None:
        self._fb_saving = False
        ok, msg = res
        if ok:
            self._saved_default_model = saved_def
            self._saved_fallback_order = list(saved_fb)
            stamp = datetime.now().strftime("%H:%M")
            self.banner.set_message(f"{msg} ({stamp})", "success")
            if self._on_providers_changed is not None:
                self._on_providers_changed()
        else:
            self.banner.set_message(msg, "error")
        self._update_fb_dirty_ui()

    def _on_fb_cancel(self) -> None:
        self.default_model_combo.blockSignals(True)
        idx = self.default_model_combo.findData(self._saved_default_model)
        if idx >= 0:
            self.default_model_combo.setCurrentIndex(idx)
        self.default_model_combo.blockSignals(False)
        self._render_fb_list(self._saved_fallback_order)
        self._update_fb_dirty_ui()
        self.banner.set_message("Discarded unsaved default/fallback changes.", "info")

    # -- Navigation / Close guard --
    def _prompt_unsaved_choice(self, text: str) -> str:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Unsaved changes")
        box.setText(text)
        box.setInformativeText("Save your changes, discard them, or stay on this screen?")
        btn_save = box.addButton("Save", QMessageBox.ButtonRole.AcceptRole)
        btn_discard = box.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
        btn_stay = box.addButton("Stay", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_stay)
        box.exec()
        clicked = box.clickedButton()
        if clicked == btn_save:
            return "save"
        if clicked == btn_discard:
            return "discard"
        return "stay"

    def confirm_leave_if_dirty(self, prompter: Optional[Callable[[str], str]] = None) -> bool:
        """Return True if leaving/closing may proceed; False to stay."""
        if not self.has_unsaved_changes():
            return True
        fn = prompter or self._prompt_unsaved_choice
        choice = fn("You have unsaved API or provider changes.")
        if choice == "stay":
            return False
        if choice == "discard":
            self.discard_all_unsaved()
            return True
        if choice == "save":
            for pid in self._dirty_card_ids():
                self._on_card_save(pid)
            if self._is_fb_dirty():
                self._on_fb_save()
            return True
        return False

    def discard_all_unsaved(self) -> bool:
        """Clear all unsaved card & fallback edits (incl. typed key text). Returns True if anything was dirty."""
        had_dirty = self.has_unsaved_changes()
        for pid in list(self._card_map.keys()):
            st = self._card_map[pid]
            if "key_edit" in st:
                st["key_edit"].blockSignals(True)
                st["key_edit"].clear()
                st["key_edit"].blockSignals(False)
                st["key_row_wrap"].hide()
                st["key_editor_open"] = False
                st["dirty"] = False
        if self._saved_fallback_order:
            self._render_fb_list(self._saved_fallback_order)
        self._update_fb_dirty_ui()
        return had_dirty

    # -- Vault lock synchronization --
    def _handle_unlock_click(self) -> None:
        if self._on_unlock_requested is not None:
            self._on_unlock_requested()
        self.refresh_lock_state(prompt_pin_if_missing=True)

    def refresh_lock_state(self, prompt_pin_if_missing: bool = False) -> None:
        unlocked = self.controller.is_vault_unlocked()
        if not unlocked:
            had_dirty = self.discard_all_unsaved()
            self.hide_preview()
            self._clear_cards()
            if had_dirty:
                self._lock_notice_text = "Vault locked - unsaved changes discarded"
            if self._lock_notice_text:
                self.locked_notice_banner.set_message(self._lock_notice_text, "warn")
                self.locked_notice_banner.show()
            else:
                self.locked_notice_banner.hide()
            self._locked_wrap.show()
            self._unlocked_scroll.hide()
            if self._refresh_timer.isActive():
                self._refresh_timer.stop()
            return

        self._lock_notice_text = ""
        self.locked_notice_banner.hide()
        self._locked_wrap.hide()
        self._unlocked_scroll.show()
        self._rebuild_cards()
        if prompt_pin_if_missing and not self.controller.is_pin_set():
            PinSetupDialog(self.controller, self).exec()
        if self.isVisible() and not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def apply_theme(self, mode: str) -> None:
        self._theme_mode = mode
        self.locked_empty.apply_theme(mode)

    # -- Remove / Import (immediate after confirmation) --
    def _on_remove_key(self, provider_id: str, display_name: str) -> None:
        reply = QMessageBox.question(
            self,
            "Remove API Key",
            f"Remove the saved {display_name} API key from the encrypted vault?\n\nIf you lose a key, you must create a new one at {display_name}.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        task = AsyncTask(self.controller.worker_remove_key, provider_id, token=CancellationToken())
        task.signals.result.connect(lambda res: self._after_key_change(res[1], "info"))
        task.signals.error.connect(lambda msg: self.banner.set_message(msg, "error"))
        self._tasks.append(task)
        self._pool.start(task)

    def _on_import_fallback(self, provider_id: str) -> None:
        task = AsyncTask(self.controller.worker_import_fallback, provider_id, token=CancellationToken())
        task.signals.result.connect(lambda res: self._after_key_change(res[1], "success" if res[0] else "warn"))
        task.signals.error.connect(lambda msg: self.banner.set_message(msg, "error"))
        self._tasks.append(task)
        self._pool.start(task)

    def _after_key_change(self, msg: str, kind: str) -> None:
        self.banner.set_message(msg, kind)
        self._rebuild_cards()
        if self._on_providers_changed is not None:
            self._on_providers_changed()

    # -- PIN-protected preview (10 s auto-hide + WDA_EXCLUDEFROMCAPTURE) --
    def _on_show_preview(self, provider_id: str, display_name: str) -> None:
        if not self.controller.is_vault_unlocked():
            self.refresh_lock_state()
            return
        if not self.controller.is_pin_set():
            if PinSetupDialog(self.controller, self).exec() != QDialog.DialogCode.Accepted:
                return
        lock_rem = self.controller.pin_lockout_remaining_sec()
        dlg = PinEntryDialog(display_name, lockout_sec=lock_rem, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        pin = dlg.take_pin()
        task = AsyncTask(self.controller.worker_reveal_preview, provider_id, pin, token=CancellationToken())
        task.signals.result.connect(lambda res, p=provider_id: self._on_preview_result(p, res))
        task.signals.error.connect(lambda msg: self.banner.set_message(msg, "error"))
        self._tasks.append(task)
        self._pool.start(task)

    def _on_preview_result(self, provider_id: str, res) -> None:
        ok, preview, msg, _lock_rem = res
        if not ok:
            self.banner.set_message(msg, "error")
            return
        self.hide_preview()
        lbl = self._preview_labels.get(provider_id)
        if lbl is None:
            return
        lbl.setText(f"Preview (auto-hides in 10 s): {preview}")
        lbl.show()
        self._preview_provider = provider_id
        top = self.window()
        if top is not None:
            set_window_capture_excluded(int(top.winId()), True)
        self._preview_timer.start()
        self.banner.set_message("Preview visible for 10 seconds (screen capture excluded while shown).", "info")

    def hide_preview(self) -> None:
        if self._preview_timer.isActive():
            self._preview_timer.stop()
        if self._preview_provider is not None:
            for lbl in self._preview_labels.values():
                lbl.setText("")
                lbl.hide()
            self._preview_provider = None
            top = self.window()
            if top is not None:
                set_window_capture_excluded(int(top.winId()), False)

    def _on_change_pin(self) -> None:
        if not self.controller.is_vault_unlocked():
            self.refresh_lock_state()
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Change Preview PIN")
        lay = QVBoxLayout(dlg)
        lay.addWidget(SectionHeader("Change 6-digit Preview PIN", "Requires your vault passphrase (no TOTP)."))
        pw = SecureKeyLineEdit("Vault passphrase")
        p1 = SecureKeyLineEdit("New 6-digit PIN")
        p1.setMaxLength(6)
        p2 = SecureKeyLineEdit("Confirm new 6-digit PIN")
        p2.setMaxLength(6)
        lay.addWidget(pw); lay.addWidget(p1); lay.addWidget(p2)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lay.addWidget(btns)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        pass_val, n1, n2 = pw.text(), p1.text().strip(), p2.text().strip()
        pw.clear(); p1.clear(); p2.clear()
        if n1 != n2:
            self.banner.set_message("New PINs did not match.", "error")
            return
        task = AsyncTask(self.controller.worker_change_pin, pass_val, n1, token=CancellationToken())
        task.signals.result.connect(lambda res: self.banner.set_message(res[1], "success" if res[0] else "error"))
        self._tasks.append(task)
        self._pool.start(task)

    # -- Availability probes --
    def _on_test_provider(self, provider_id: str, deep: bool = False) -> Optional[AsyncTask]:
        task = AsyncTask(self.controller.worker_test_provider, provider_id, deep, token=CancellationToken())
        task.signals.result.connect(lambda res, p=provider_id: self._on_probe_done(p, res))
        task.signals.error.connect(lambda msg: self.banner.set_message(msg, "error"))
        self._tasks.append(task)
        self._pool.start(task)
        return task

    def _on_probe_done(self, provider_id: str, res: AvailabilityResult) -> None:
        st = self._card_map.get(provider_id)
        if st and "status_badge" in st:
            st["status_badge"].setText(res.label)
            st["status_badge"].set_kind(_badge_kind_for_status(res.status))
            st["status_badge"].setToolTip(res.reason)
        self.banner.set_message(f"{provider_id}: {res.label} — {res.reason}", "success" if res.status == AvailabilityStatus.AVAILABLE else "warn")

    def check_all_async(self, force: bool = True) -> Optional[AsyncTask]:
        if not self.controller.is_vault_unlocked():
            return None
        self.btn_check_all.setEnabled(False)
        task = AsyncTask(self.controller.worker_check_all, force, token=CancellationToken())
        task.signals.result.connect(self._on_check_all_done)
        task.signals.error.connect(lambda msg: (self.btn_check_all.setEnabled(True), self.banner.set_message(msg, "error")))
        self._tasks.append(task)
        self._pool.start(task)
        return task

    def _on_check_all_done(self, payload) -> None:
        _res, last_hms = payload
        self.btn_check_all.setEnabled(True)
        if last_hms:
            self.last_checked_label.setText(f"Last checked: {last_hms}")
        if not self.has_unsaved_changes():
            self._rebuild_cards()
        if self._event_rows:
            self.scan_events_async()

    # -- Event assignment table --
    def scan_events_async(self) -> Optional[AsyncTask]:
        if not self.controller.is_vault_unlocked():
            return None
        task = AsyncTask(self.controller.worker_scan_events, token=CancellationToken())
        task.signals.result.connect(self._populate_events_table)
        task.signals.error.connect(lambda msg: self.banner.set_message(msg, "error"))
        self._tasks.append(task)
        self._pool.start(task)
        return task

    def _populate_events_table(self, rows: List[EventAssignmentRow]) -> None:
        import os as _os

        self._event_rows = rows
        self.events_table.setRowCount(len(rows))
        cur_root = ""
        if getattr(self, "event_context", None) is not None:
            cur_root = _os.path.normcase(self.event_context.current_event_root or "")
        select_row = -1
        for r_idx, row in enumerate(rows):
            it_ev = QTableWidgetItem(row.event_name)
            it_pr = QTableWidgetItem(row.primary_label)
            it_fb = QTableWidgetItem(" → ".join(row.fallback_order) if row.fallback_order else "—")
            it_st = QTableWidgetItem(row.status_label)
            if not row.has_manifest:
                for it in (it_ev, it_pr, it_fb, it_st):
                    it.setForeground(Qt.GlobalColor.gray)
            self.events_table.setItem(r_idx, 0, it_ev)
            self.events_table.setItem(r_idx, 1, it_pr)
            self.events_table.setItem(r_idx, 2, it_fb)
            self.events_table.setItem(r_idx, 3, it_st)
            btn = SecondaryButton("Change")
            btn.setEnabled(row.has_manifest)
            btn.clicked.connect(lambda _=False, er=row: self._on_change_event_provider(er))
            self.events_table.setCellWidget(r_idx, 4, btn)
            if cur_root and _os.path.normcase(row.event_root or "") == cur_root:
                select_row = r_idx
        if select_row >= 0:
            self.events_table.selectRow(select_row)

    def _on_change_event_provider(self, row: EventAssignmentRow) -> None:
        if not self.controller.is_vault_unlocked():
            self.refresh_lock_state()
            return
        opts = self.controller.list_selectable_models()
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Assign Provider — {row.event_name}")
        lay = QVBoxLayout(dlg)
        lay.addWidget(SectionHeader(f"Transcription provider for {row.event_name}", "Stored in manifest.json as names only (never API keys)."))
        combo = QComboBox()
        for qid, label in opts:
            combo.addItem(label, qid)
        lay.addWidget(combo)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lay.addWidget(btns)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        chosen = str(combo.currentData() or LOCAL_FALLBACK_MODEL_ID)
        task = AsyncTask(self.controller.worker_assign_event_provider, row.event_root, chosen, token=CancellationToken())
        task.signals.result.connect(lambda _cfg: (self.banner.set_message(f"Updated {row.event_name} -> {chosen}", "success"), self.scan_events_async()))
        task.signals.error.connect(lambda msg: self.banner.set_message(msg, "error"))
        self._tasks.append(task)
        self._pool.start(task)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self.controller.is_vault_unlocked() and not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        self.hide_preview()
        if self._refresh_timer.isActive():
            self._refresh_timer.stop()
        super().hideEvent(event)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        if event.type() in (QEvent.Type.WindowStateChange, QEvent.Type.ActivationChange):
            top = self.window()
            if top is not None and (top.isMinimized() or not top.isActiveWindow()):
                self.hide_preview()
        super().changeEvent(event)
