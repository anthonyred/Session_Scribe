"""
gui_qt/views/vault_dialogs.py

Phase Q3 Voice Vault Qt Dialogs (parity with gui/vault_dialog.py):
  1. UnlockVaultDialog
  2. InitializeVaultDialog (generated BIP-39/word-list + manual + 140 ms debounced async zxcvbn)
  3. ChangePassphraseDialog
  4. ForgotPassphraseDialog (type ERASE VAULT case/whitespace-insensitive with live indicator)
  5. PassphraseAgeWarningDialog
  6. DestructiveConfirmationDialog (re-auth passphrase + TOTP)
  7. QuarantineManagerDialog
  8. BulkDeleteDialog (type PURGE ALL PROFILES + passphrase + TOTP)
  9. VaultRequiredForTranscriptionDialog

Security & UX invariants:
  - All Argon2id, DPAPI, vault I/O, and zxcvbn run in AsyncTask workers.
  - Password echo mode; fields cleared on close; never logged; never copied to clipboard.
  - Centered over parent & clamped to screen; minimum sizes; Enter/Esc; focus in first field.
  - Reserved error/status label height so layout NEVER jumps when errors appear.
  - No double submit; closing dialog mid-run cancels active task cleanly.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QThreadPool, QTimer, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QProgressBar,
    QVBoxLayout,
    QWidget,
)

from scribe_core.quarantine_manager import BULK_CONFIRMATION_TEXT

from ..controllers.vault_controller import VaultController, matches_bulk_phrase, matches_erase_phrase
from ..theme.tokens import SPACE
from ..workers.async_task import AsyncTask, CancellationToken
from .components import Banner, DangerButton, PrimaryButton, SecondaryButton, TextField


def _center_and_clamp(dlg: QDialog, parent: Optional[QWidget], width: int, height: int) -> None:
    dlg.resize(width, height)
    screen = (parent.screen() if parent is not None else None) or QGuiApplication.primaryScreen()
    if screen is not None:
        avail = screen.availableGeometry()
        w = min(width, max(dlg.minimumWidth(), avail.width() - 32))
        h = min(height, max(dlg.minimumHeight(), avail.height() - 32))
        dlg.resize(w, h)
        if parent is not None and parent.isVisible():
            pg = parent.frameGeometry()
            x = pg.center().x() - w // 2
            y = pg.center().y() - h // 2
        else:
            x = avail.center().x() - w // 2
            y = avail.center().y() - h // 2
        x = max(avail.left() + 8, min(x, avail.right() - w - 8))
        y = max(avail.top() + 8, min(y, avail.bottom() - h - 8))
        dlg.move(x, y)


class _BaseVaultDialog(QDialog):
    """Shared async lifecycle, reserved error slot, centering, and secret-clearing on close."""

    def __init__(self, title: str, controller: VaultController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle(title)
        self.setModal(True)
        self.setWindowFlags(
            (self.windowFlags() | Qt.WindowType.WindowCloseButtonHint)
            & ~Qt.WindowType.WindowContextHelpButtonHint
        )
        self._pool = QThreadPool.globalInstance()
        self._active_task: Optional[AsyncTask] = None
        self._secret_edits: List[QLineEdit] = []
        self._busy = False

        self.root_layout = QVBoxLayout(self)
        self.root_layout.setContentsMargins(SPACE["xl"], SPACE["xl"], SPACE["xl"], SPACE["xl"])
        self.root_layout.setSpacing(SPACE["sm"])

        self.status_label = QLabel("")
        self.status_label.setProperty("ssRole", "errorText")
        self.status_label.setWordWrap(True)
        self.status_label.setFixedHeight(34)  # Reserved slot — zero layout jump

    def _register_secret_edit(self, edit: QLineEdit) -> QLineEdit:
        edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._secret_edits.append(edit)
        return edit

    def _clear_secrets(self) -> None:
        for ed in self._secret_edits:
            try:
                ed.clear()
            except Exception:
                pass

    def _submit_worker(
        self,
        fn: Callable,
        *args,
        on_result: Optional[Callable] = None,
        on_error: Optional[Callable] = None,
        on_finished: Optional[Callable] = None,
    ) -> AsyncTask:
        self._cancel_active()
        task = AsyncTask(fn, *args, token=CancellationToken())
        if on_result:
            task.signals.result.connect(on_result)
        task.signals.error.connect(on_error or (lambda msg: self._set_status(msg, is_error=True)))
        if on_finished:
            task.signals.finished.connect(on_finished)
        self._active_task = task
        self._pool.start(task)
        return task

    def _cancel_active(self) -> None:
        if self._active_task is not None:
            self._active_task.cancel()
            self._active_task = None

    def _set_status(self, text: str, is_error: bool = True) -> None:
        self.status_label.setProperty("ssRole", "errorText" if is_error else "hint")
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)
        self.status_label.setText(text)

    def _finish_cleanup(self) -> None:
        self._cancel_active()
        self._clear_secrets()

    def reject(self) -> None:
        self._finish_cleanup()
        super().reject()

    def accept(self) -> None:
        self._finish_cleanup()
        super().accept()

    def closeEvent(self, event) -> None:
        self._finish_cleanup()
        super().closeEvent(event)


class _DebouncedStrengthMixin:
    """140 ms debounced async zxcvbn evaluator that discards stale out-of-order results."""

    def _init_strength_meter(self, edit: QLineEdit, bar: QProgressBar, label: QLabel) -> None:
        self._str_bar = bar
        self._str_lbl = label
        self._str_req_id = 0
        self._str_timer = QTimer(self)  # type: ignore[arg-type]
        self._str_timer.setSingleShot(True)
        self._str_timer.setInterval(140)
        self._str_timer.timeout.connect(lambda: self._fire_strength(edit.text()))
        edit.textChanged.connect(lambda _t: self._str_timer.start())

    def _fire_strength(self, pwd: str) -> None:
        self._str_req_id += 1
        req_id = self._str_req_id
        if not pwd:
            self._str_bar.setValue(0)
            self._str_lbl.setText("Enter a passphrase to check strength.")
            return
        task = AsyncTask(self.controller.worker_evaluate_strength, pwd, req_id, token=CancellationToken())  # type: ignore[attr-defined]
        task.signals.result.connect(self._on_strength_result)
        self._pool.start(task)  # type: ignore[attr-defined]

    def _on_strength_result(self, payload: dict) -> None:
        if payload.get("cancelled") or payload.get("request_id") != self._str_req_id:
            return  # Discard stale result
        st = payload.get("strength") or {}
        pct = min(100, max(0, int(st.get("score", 0)))) if st else 0
        label = st.get("label", "Weak")
        self._str_bar.setValue(pct)
        self._str_lbl.setText(f"Strength: {label}")


class UnlockVaultDialog(_BaseVaultDialog):
    """Unlock Voice Vault off UI thread with busy state, throttle parity, and no double submit."""

    def __init__(self, controller: VaultController, parent: Optional[QWidget] = None, show_forgot: bool = True) -> None:
        super().__init__("Unlock Voice Vault", controller, parent)
        self.setMinimumSize(420, 270)
        self.success = False
        self.forgot_requested = False

        self.banner = Banner("Enter your passphrase to unlock speaker identities and biometrics.", "info")
        self.root_layout.addWidget(self.banner)

        self.pass_field = TextField("Master Passphrase", "Enter passphrase", hint=" ")
        self._register_secret_edit(self.pass_field.edit)
        self.root_layout.addWidget(self.pass_field)

        self.totp_field = TextField("2FA Code (if prompted)", "6-digit code (optional)")
        self.root_layout.addWidget(self.totp_field)
        self.root_layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        self.btn_forgot = SecondaryButton("Forgot passphrase?")
        self.btn_forgot.clicked.connect(self._on_forgot)
        self.btn_forgot.setVisible(show_forgot)
        btn_row.addWidget(self.btn_forgot)
        btn_row.addStretch(1)
        self.btn_cancel = SecondaryButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_unlock = PrimaryButton("Unlock")
        self.btn_unlock.setDefault(True)
        self.btn_unlock.clicked.connect(self.submit_unlock)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_unlock)
        self.root_layout.addLayout(btn_row)

        _center_and_clamp(self, parent, 460, 320)
        self.pass_field.edit.setFocus()

    def _on_forgot(self) -> None:
        self.forgot_requested = True
        self.reject()

    def submit_unlock(self) -> Optional[AsyncTask]:
        if self._busy:
            return None
        pwd = self.pass_field.text()
        if not pwd:
            self._set_status("Please enter your passphrase.")
            return None
        self._busy = True
        self.btn_unlock.setEnabled(False)
        self.btn_unlock.setText("Unlocking...")
        self._set_status("Verifying passphrase...", is_error=False)

        def _done(res) -> None:
            ok, msg = res
            if ok:
                self.success = True
                self.accept()
            else:
                self._set_status(msg, is_error=True)
                self.pass_field.edit.selectAll()
                self.pass_field.edit.setFocus()

        def _fin() -> None:
            self._busy = False
            if self.isVisible():
                self.btn_unlock.setEnabled(True)
                self.btn_unlock.setText("Unlock")

        return self._submit_worker(
            self.controller.worker_unlock,
            pwd,
            self.totp_field.text().strip(),
            on_result=_done,
            on_finished=_fin,
        )


class InitializeVaultDialog(_BaseVaultDialog, _DebouncedStrengthMixin):
    """Initialize Voice Vault with generated memorable passphrase or manual entry + strength meter."""

    def __init__(self, controller: VaultController, parent: Optional[QWidget] = None) -> None:
        super().__init__("Set up Voice Vault", controller, parent)
        self.setMinimumSize(480, 420)
        self.success = False

        self.root_layout.addWidget(Banner("Create a strong passphrase. There is no recovery key by design.", "warn"))

        gen_row = QHBoxLayout()
        self.btn_generate = SecondaryButton("Generate 6-Word Passphrase")
        self.btn_generate.clicked.connect(self._on_generate)
        gen_row.addWidget(self.btn_generate)
        self.generated_hint = QLabel("Generated passphrase stays masked — never copied to clipboard.")
        self.generated_hint.setProperty("ssRole", "hint")
        gen_row.addWidget(self.generated_hint, 1)
        self.root_layout.addLayout(gen_row)

        self.pass_field = TextField("Passphrase", "At least 12 characters")
        self._register_secret_edit(self.pass_field.edit)
        self.confirm_field = TextField("Confirm Passphrase", "Re-enter passphrase")
        self._register_secret_edit(self.confirm_field.edit)
        self.root_layout.addWidget(self.pass_field)
        self.root_layout.addWidget(self.confirm_field)

        self.strength_bar = QProgressBar()
        self.strength_bar.setRange(0, 100)
        self.strength_bar.setValue(0)
        self.strength_bar.setTextVisible(False)
        self.strength_label = QLabel("Enter a passphrase to check strength.")
        self.strength_label.setProperty("ssRole", "hint")
        self.root_layout.addWidget(self.strength_bar)
        self.root_layout.addWidget(self.strength_label)
        self._init_strength_meter(self.pass_field.edit, self.strength_bar, self.strength_label)

        self.root_layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = SecondaryButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_create = PrimaryButton("Create Vault")
        self.btn_create.setDefault(True)
        self.btn_create.clicked.connect(self.submit_initialize)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_create)
        self.root_layout.addLayout(btn_row)

        _center_and_clamp(self, parent, 520, 440)
        self.pass_field.edit.setFocus()

    def _on_generate(self) -> None:
        phrase = self.controller.generate_passphrase(6)
        self.pass_field.setText(phrase)
        self.confirm_field.setText(phrase)
        self._set_status("Generated 6-word passphrase (masked).", is_error=False)

    def submit_initialize(self) -> Optional[AsyncTask]:
        if self._busy:
            return None
        self._busy = True
        self.btn_create.setEnabled(False)
        self.btn_create.setText("Creating...")

        def _done(res) -> None:
            ok, msg = res
            if ok:
                self.success = True
                self.accept()
            else:
                self._set_status(msg, is_error=True)

        def _fin() -> None:
            self._busy = False
            if self.isVisible():
                self.btn_create.setEnabled(True)
                self.btn_create.setText("Create Vault")

        return self._submit_worker(
            self.controller.worker_initialize,
            self.pass_field.text(),
            self.confirm_field.text(),
            on_result=_done,
            on_finished=_fin,
        )


class ChangePassphraseDialog(_BaseVaultDialog, _DebouncedStrengthMixin):
    """Change master passphrase with 140 ms debounced strength meter and async key re-wrap."""

    def __init__(self, controller: VaultController, parent: Optional[QWidget] = None) -> None:
        super().__init__("Change Vault Passphrase", controller, parent)
        self.setMinimumSize(460, 400)
        self.success = False

        self.old_field = TextField("Current Passphrase", "Current passphrase")
        self._register_secret_edit(self.old_field.edit)
        self.new_field = TextField("New Passphrase", "New passphrase")
        self._register_secret_edit(self.new_field.edit)
        self.confirm_field = TextField("Confirm New Passphrase", "Re-enter new passphrase")
        self._register_secret_edit(self.confirm_field.edit)
        self.totp_field = TextField("2FA Code (if enabled)", "6-digit code (optional)")
        self._has_totp = self.controller.totp_mgr.is_enrolled()
        self.totp_field.setVisible(self._has_totp)

        for w in (self.old_field, self.new_field, self.confirm_field, self.totp_field):
            self.root_layout.addWidget(w)

        self.strength_bar = QProgressBar()
        self.strength_bar.setRange(0, 100)
        self.strength_bar.setTextVisible(False)
        self.strength_label = QLabel("Enter a new passphrase to check strength.")
        self.strength_label.setProperty("ssRole", "hint")
        self.root_layout.addWidget(self.strength_bar)
        self.root_layout.addWidget(self.strength_label)
        self._init_strength_meter(self.new_field.edit, self.strength_bar, self.strength_label)

        self.root_layout.addWidget(self.status_label)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = SecondaryButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_submit = PrimaryButton("Update Passphrase")
        self.btn_submit.setDefault(True)
        self.btn_submit.clicked.connect(self.submit_change)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_submit)
        self.root_layout.addLayout(btn_row)

        _center_and_clamp(self, parent, 500, 460)
        self.old_field.edit.setFocus()

    def submit_change(self) -> Optional[AsyncTask]:
        if self._busy:
            return None
        self._busy = True
        self.btn_submit.setEnabled(False)
        self.btn_submit.setText("Updating...")

        def _done(res) -> None:
            ok, msg = res
            if ok:
                self.success = True
                self.accept()
            else:
                self._set_status(msg, is_error=True)

        def _fin() -> None:
            self._busy = False
            if self.isVisible():
                self.btn_submit.setEnabled(True)
                self.btn_submit.setText("Update Passphrase")

        return self._submit_worker(
            self.controller.worker_change_passphrase,
            self.old_field.text(),
            self.new_field.text(),
            self.confirm_field.text(),
            self.totp_field.text().strip(),
            on_result=_done,
            on_finished=_fin,
        )


class ForgotPassphraseDialog(_BaseVaultDialog):
    """Permanent vault erase flow: type 'ERASE VAULT' (case/whitespace-insensitive) with live indicator."""

    def __init__(self, controller: VaultController, parent: Optional[QWidget] = None) -> None:
        super().__init__("Forgot Passphrase / Erase Vault", controller, parent)
        self.setMinimumSize(460, 290)
        self.erased = False

        self.root_layout.addWidget(
            Banner("Permanent action: erasing removes all encrypted profiles and alias maps.", "error")
        )
        self.confirm_field = TextField("Type ERASE VAULT to confirm", "ERASE VAULT")
        self.confirm_field.edit.textChanged.connect(self._on_phrase_changed)
        self.root_layout.addWidget(self.confirm_field)

        self.match_label = QLabel("Type 'ERASE VAULT' to enable erasure.")
        self.match_label.setProperty("ssRole", "hint")
        self.match_label.setFixedHeight(20)
        self.root_layout.addWidget(self.match_label)
        self.root_layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = SecondaryButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_erase = DangerButton("Erase Vault Permanently")
        self.btn_erase.setEnabled(False)
        self.btn_erase.clicked.connect(self.submit_erase)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_erase)
        self.root_layout.addLayout(btn_row)

        _center_and_clamp(self, parent, 500, 320)
        self.confirm_field.edit.setFocus()

    def _on_phrase_changed(self, text: str) -> None:
        if matches_erase_phrase(text):
            self.match_label.setText("✓ Phrase matches — Erasure enabled")
            self.btn_erase.setEnabled(True)
        elif text.strip():
            self.match_label.setText("Phrase does not match 'ERASE VAULT'")
            self.btn_erase.setEnabled(False)
        else:
            self.match_label.setText("Type 'ERASE VAULT' to enable erasure.")
            self.btn_erase.setEnabled(False)

    def submit_erase(self) -> Optional[AsyncTask]:
        if self._busy or not matches_erase_phrase(self.confirm_field.text()):
            return None
        self._busy = True
        self.btn_erase.setEnabled(False)
        self.btn_erase.setText("Erasing...")

        def _done(res) -> None:
            ok, msg = res
            if ok:
                self.erased = True
                self.accept()
            else:
                self._set_status(msg, is_error=True)

        def _fin() -> None:
            self._busy = False
            if self.isVisible():
                self.btn_erase.setText("Erase Vault Permanently")
                self._on_phrase_changed(self.confirm_field.text())

        return self._submit_worker(
            self.controller.worker_erase_vault,
            self.confirm_field.text(),
            on_result=_done,
            on_finished=_fin,
        )


class PassphraseAgeWarningDialog(_BaseVaultDialog):
    """Warns when vault passphrase is older than 365 days (Change Now / Snooze 7 days)."""

    def __init__(self, controller: VaultController, age_days: int, parent: Optional[QWidget] = None) -> None:
        super().__init__("Passphrase Reminder", controller, parent)
        self.setMinimumSize(420, 210)
        self.change_now = False

        self.root_layout.addWidget(
            Banner(f"Your vault passphrase is {age_days} days old. Consider rotating it.", "warn")
        )
        self.root_layout.addWidget(self.status_label)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_snooze = SecondaryButton("Remind in 7 days")
        self.btn_snooze.clicked.connect(self._on_snooze)
        self.btn_change = PrimaryButton("Change Passphrase Now")
        self.btn_change.setDefault(True)
        self.btn_change.clicked.connect(self._on_change_now)
        btn_row.addWidget(self.btn_snooze)
        btn_row.addWidget(self.btn_change)
        self.root_layout.addLayout(btn_row)
        _center_and_clamp(self, parent, 460, 220)

    def _on_snooze(self) -> None:
        self._submit_worker(self.controller.worker_snooze_age_warning, 7, on_result=lambda _r: self.reject())

    def _on_change_now(self) -> None:
        self.change_now = True
        self.accept()


class DestructiveConfirmationDialog(_BaseVaultDialog):
    """Re-authentication dialog (master passphrase + TOTP) for destructive vault actions."""

    def __init__(self, controller: VaultController, action_label: str, parent: Optional[QWidget] = None) -> None:
        super().__init__("Confirm Destructive Action", controller, parent)
        self.setMinimumSize(430, 290)
        self.confirmed = False
        self.passphrase_value = ""
        self.totp_value = ""

        self.root_layout.addWidget(Banner(f"Re-authenticate to proceed: {action_label}", "warn"))
        self.pass_field = TextField("Master Passphrase", "Enter passphrase")
        self._register_secret_edit(self.pass_field.edit)
        self.totp_field = TextField("2FA Code (TOTP)", "6-digit code")
        self.root_layout.addWidget(self.pass_field)
        self.root_layout.addWidget(self.totp_field)
        self.root_layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = SecondaryButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_confirm = DangerButton("Confirm")
        self.btn_confirm.setDefault(True)
        self.btn_confirm.clicked.connect(self._on_confirm)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_confirm)
        self.root_layout.addLayout(btn_row)

        _center_and_clamp(self, parent, 460, 320)
        self.pass_field.edit.setFocus()

    def _on_confirm(self) -> None:
        if not self.pass_field.text():
            self._set_status("Master passphrase is required.")
            return
        self.passphrase_value = self.pass_field.text()
        self.totp_value = self.totp_field.text().strip()
        self.confirmed = True
        self.accept()


class QuarantineManagerDialog(_BaseVaultDialog):
    """Lists quarantined profiles and allows Restore / Crypto-Shred (with fresh re-auth)."""

    def __init__(self, controller: VaultController, parent: Optional[QWidget] = None) -> None:
        super().__init__("Quarantine Manager (24h Hold)", controller, parent)
        self.setMinimumSize(500, 340)

        self.root_layout.addWidget(Banner("Profiles stay recoverable for 24 hours before crypto-shredding is allowed.", "info"))
        self.list_widget = QListWidget()
        self.root_layout.addWidget(self.list_widget, 1)
        self.root_layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        self.btn_refresh = SecondaryButton("Refresh")
        self.btn_refresh.clicked.connect(self.refresh_list)
        self.btn_restore = SecondaryButton("Restore Selected")
        self.btn_restore.clicked.connect(self._on_restore)
        self.btn_shred = DangerButton("Crypto-Shred Selected")
        self.btn_shred.clicked.connect(self._on_shred)
        self.btn_close = PrimaryButton("Close")
        self.btn_close.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_refresh)
        btn_row.addWidget(self.btn_restore)
        btn_row.addWidget(self.btn_shred)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_close)
        self.root_layout.addLayout(btn_row)

        _center_and_clamp(self, parent, 580, 380)
        self.refresh_list()

    def refresh_list(self) -> AsyncTask:
        def _done(rows: List[Dict]) -> None:
            self.list_widget.clear()
            for r in rows:
                sid = r.get("spk_id", "?")
                st = r.get("status", "quarantined")
                self.list_widget.addItem(f"{sid}  ({st})")
            if not rows:
                self._set_status("No profiles currently in quarantine.", is_error=False)

        return self._submit_worker(self.controller.worker_list_quarantined, on_result=_done)

    def _selected_spk_id(self) -> str:
        item = self.list_widget.currentItem()
        if not item:
            return ""
        return item.text().split()[0].strip()

    def _on_restore(self) -> None:
        spk_id = self._selected_spk_id()
        if not spk_id:
            self._set_status("Select a quarantined profile first.")
            return
        auth = DestructiveConfirmationDialog(self.controller, f"Restore {spk_id}", self)
        if auth.exec() == QDialog.DialogCode.Accepted and auth.confirmed:
            self._submit_worker(
                self.controller.worker_quarantine_restore,
                spk_id,
                auth.passphrase_value,
                auth.totp_value,
                on_result=lambda res: (self._set_status(res[1], not res[0]), self.refresh_list() if res[0] else None),
            )
            auth.passphrase_value = ""

    def _on_shred(self) -> None:
        spk_id = self._selected_spk_id()
        if not spk_id:
            self._set_status("Select a quarantined profile first.")
            return
        auth = DestructiveConfirmationDialog(self.controller, f"Crypto-Shred {spk_id}", self)
        if auth.exec() == QDialog.DialogCode.Accepted and auth.confirmed:
            self._submit_worker(
                self.controller.worker_quarantine_shred,
                spk_id,
                auth.passphrase_value,
                auth.totp_value,
                on_result=lambda res: (self._set_status(res[1], not res[0]), self.refresh_list() if res[0] else None),
            )
            auth.passphrase_value = ""


class BulkDeleteDialog(_BaseVaultDialog):
    """Bulk profile quarantine requiring exact confirmation phrase + passphrase + TOTP."""

    def __init__(self, controller: VaultController, spk_ids: List[str], parent: Optional[QWidget] = None) -> None:
        super().__init__("Bulk Quarantine Profiles", controller, parent)
        self.setMinimumSize(460, 380)
        self.spk_ids = list(spk_ids)
        self.success = False

        self.root_layout.addWidget(
            Banner(f"Quarantine {len(self.spk_ids)} profile(s). Type '{BULK_CONFIRMATION_TEXT}' to confirm.", "error")
        )
        self.phrase_field = TextField("Confirmation Phrase", BULK_CONFIRMATION_TEXT)
        self.phrase_field.edit.textChanged.connect(self._on_phrase_changed)
        self.pass_field = TextField("Master Passphrase", "Enter passphrase")
        self._register_secret_edit(self.pass_field.edit)
        self.totp_field = TextField("2FA Code (TOTP)", "6-digit code (optional if disabled)")
        for w in (self.phrase_field, self.pass_field, self.totp_field):
            self.root_layout.addWidget(w)
        self.root_layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = SecondaryButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_confirm = DangerButton("Quarantine All")
        self.btn_confirm.setEnabled(False)
        self.btn_confirm.clicked.connect(self.submit_bulk)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_confirm)
        self.root_layout.addLayout(btn_row)

        _center_and_clamp(self, parent, 500, 410)
        self.phrase_field.edit.setFocus()

    def _on_phrase_changed(self, text: str) -> None:
        self.btn_confirm.setEnabled(matches_bulk_phrase(text))

    def submit_bulk(self) -> Optional[AsyncTask]:
        if self._busy or not matches_bulk_phrase(self.phrase_field.text()):
            return None
        self._busy = True
        self.btn_confirm.setEnabled(False)
        self.btn_confirm.setText("Working...")

        def _done(res) -> None:
            ok, msg = res
            if ok:
                self.success = True
                self.accept()
            else:
                self._set_status(msg, is_error=True)

        def _fin() -> None:
            self._busy = False
            if self.isVisible():
                self.btn_confirm.setText("Quarantine All")
                self._on_phrase_changed(self.phrase_field.text())

        return self._submit_worker(
            self.controller.worker_bulk_quarantine,
            self.spk_ids,
            self.pass_field.text(),
            self.totp_field.text().strip(),
            self.phrase_field.text().strip(),
            on_result=_done,
            on_finished=_fin,
        )


class VaultRequiredForTranscriptionDialog(_BaseVaultDialog):
    """Short gate dialog shown when starting transcription while vault is locked or uninitialized."""

    def __init__(
        self,
        controller: VaultController,
        action: str = "transcription",
        needs_setup: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__("Voice Vault Required", controller, parent)
        self.setMinimumSize(420, 210)
        self.action_clicked = False

        verb = "set up" if needs_setup else "unlock"
        self.root_layout.addWidget(
            Banner(f"Please {verb} your Voice Vault before running {action}.", "warn")
        )
        msg = QLabel("Speaker identities and alias links stay protected while the vault is locked.")
        msg.setWordWrap(True)
        msg.setProperty("ssRole", "muted")
        self.root_layout.addWidget(msg)
        self.root_layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = SecondaryButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_action = PrimaryButton("Set up Vault" if needs_setup else "Unlock Vault")
        self.btn_action.setDefault(True)
        self.btn_action.clicked.connect(self._on_action)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_action)
        self.root_layout.addLayout(btn_row)

        _center_and_clamp(self, parent, 460, 220)

    def _on_action(self) -> None:
        self.action_clicked = True
        self.accept()


class TOTPSetupDialog(_BaseVaultDialog):
    """In-memory TOTP 2FA setup/reset dialog (QR never saved to disk)."""

    def __init__(self, controller: VaultController, parent: Optional[QWidget] = None) -> None:
        super().__init__("Set Up Two-Factor Authentication (TOTP)", controller, parent)
        self.setMinimumSize(460, 380)
        self.success = False
        self._secret = controller.totp_mgr.generate_new_secret()
        self._secret_revealed = False

        self.root_layout.addWidget(
            Banner("Scan with your authenticator app or reveal the offline setup key. QR is kept in memory only.", "info")
        )
        self.qr_label = QLabel("QR preview ready in memory")
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setFixedHeight(140)
        self._render_qr()
        self.root_layout.addWidget(self.qr_label)

        key_row = QHBoxLayout()
        self.btn_reveal = SecondaryButton("Reveal Setup Key")
        self.btn_reveal.clicked.connect(self._toggle_secret)
        self.key_label = QLabel("Hidden — click 'Reveal Setup Key' to view offline key.")
        self.key_label.setProperty("ssRole", "hint")
        self.key_label.setWordWrap(True)
        key_row.addWidget(self.btn_reveal)
        key_row.addWidget(self.key_label, 1)
        self.root_layout.addLayout(key_row)

        self.code_field = TextField("6-Digit Verification Code", "123456")
        self.root_layout.addWidget(self.code_field)
        self.root_layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = SecondaryButton("Cancel / Skip")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_enable = PrimaryButton("Verify & Enable 2FA")
        self.btn_enable.setDefault(True)
        self.btn_enable.clicked.connect(self.submit_totp)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_enable)
        self.root_layout.addLayout(btn_row)

        _center_and_clamp(self, parent, 500, 460)
        self.code_field.edit.setFocus()

    def _render_qr(self) -> None:
        try:
            import io
            from PySide6.QtGui import QPixmap
            uri = self.controller.totp_mgr.get_provisioning_uri(self._secret)
            pil_img = self.controller.totp_mgr.get_qr_image_in_memory(uri)
            buf = io.BytesIO()
            pil_img.save(buf, format="PNG")
            pm = QPixmap()
            pm.loadFromData(buf.getvalue(), "PNG")
            if not pm.isNull():
                self.qr_label.setPixmap(pm.scaled(132, 132, Qt.AspectRatioMode.KeepAspectRatio))
        except Exception as exc:
            self.qr_label.setText(f"[QR unavailable: enter setup key manually — {exc}]")

    def _toggle_secret(self) -> None:
        self._secret_revealed = not self._secret_revealed
        if self._secret_revealed:
            self.key_label.setText(f"Setup Key: {self._secret}")
            self.btn_reveal.setText("Hide Setup Key")
        else:
            self.key_label.setText("Hidden — click 'Reveal Setup Key' to view offline key.")
            self.btn_reveal.setText("Reveal Setup Key")

    def _finish_cleanup(self) -> None:
        self._secret = ""
        self.key_label.setText("")
        super()._finish_cleanup()

    def submit_totp(self) -> Optional[AsyncTask]:
        if self._busy:
            return None
        self._busy = True
        self.btn_enable.setEnabled(False)
        self.btn_enable.setText("Verifying...")

        def _done(res) -> None:
            ok, msg = res
            if ok:
                self.success = True
                self.accept()
            else:
                self._set_status(msg, is_error=True)

        def _fin() -> None:
            self._busy = False
            if self.isVisible():
                self.btn_enable.setEnabled(True)
                self.btn_enable.setText("Verify & Enable 2FA")

        return self._submit_worker(
            self.controller.worker_enroll_totp,
            self._secret,
            self.code_field.text().strip(),
            on_result=_done,
            on_finished=_fin,
        )
