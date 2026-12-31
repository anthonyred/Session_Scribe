"""
gui_qt/views/providers_dialog.py

Qt Providers & Keys dialog:
- Add / replace / remove API keys per provider (stored via Windows DPAPI under
  %LOCALAPPDATA%\\SessionScribe\\providers\\, masked last-4 only).
- Async "Test" button (free probe first; optional deep probe for NVIDIA gRPC).
- Per-provider "Allow sending audio to this provider" toggle, OFF by default,
  listing exactly what is sent + clickable data-retention link.
- Optional Deepgram regional endpoint (Global vs India api.in.deepgram.com).
- Ordered fallback list editor (allowed providers only, always ends with Local Whisper).
"""

from __future__ import annotations

from typing import Dict, Optional

from PySide6.QtCore import QThreadPool, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..controllers.providers_controller import ProviderSummary, ProvidersController
from ..theme.tokens import SPACE
from ..workers.async_task import AsyncTask, CancellationToken
from .components import Badge, Banner, Card, DangerButton, PrimaryButton, SecondaryButton, SectionHeader
from scribe_core.stt_providers import AvailabilityResult, AvailabilityStatus, LOCAL_FALLBACK_MODEL_ID


def _status_badge_kind(status: str) -> str:
    if status == AvailabilityStatus.AVAILABLE:
        return "success"
    if status in (
        AvailabilityStatus.INVALID_KEY,
        AvailabilityStatus.NOT_AVAILABLE,
        AvailabilityStatus.QUOTA_EXCEEDED,
        AvailabilityStatus.OFFLINE,
        AvailabilityStatus.SERVER_ERROR,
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


class ProvidersDialog(QDialog):
    """Manage STT providers, DPAPI-encrypted API keys, audio-sharing consent, and fallback order."""

    def __init__(
        self,
        controller: Optional[ProvidersController] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller or ProvidersController()
        self._pool = QThreadPool.globalInstance()
        self._tasks: list[AsyncTask] = []
        self._cards_widgets: Dict[str, dict] = {}

        self.setWindowTitle("STT Providers & Keys")
        self.setMinimumSize(780, 620)
        self.resize(860, 700)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(SPACE["lg"], SPACE["md"], SPACE["lg"], SPACE["md"])
        outer.setSpacing(SPACE["sm"])

        outer.addWidget(
            SectionHeader(
                "Speech-to-Text Providers & API Keys",
                "Keys are encrypted with Windows DPAPI (current user) outside the repo and vault. Build\\.env works as a fallback.",
            )
        )

        self.banner = Banner(
            "Audio sharing is OFF by default for every cloud provider. Only audio chunks are sent — never speaker names, embeddings, or event metadata.",
            "info",
        )
        outer.addWidget(self.banner)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        self._body_lay = QVBoxLayout(body)
        self._body_lay.setContentsMargins(0, 0, SPACE["sm"], 0)
        self._body_lay.setSpacing(SPACE["sm"])
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        self._build_provider_cards()
        self._build_fallback_section()

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(self.reject)
        btns.accepted.connect(self.accept)
        outer.addWidget(btns)

    def _build_provider_cards(self) -> None:
        for summary in self.controller.list_provider_summaries():
            if summary.is_local:
                continue
            card = Card(padding=SPACE["md"])
            pid = summary.provider_id

            top = QHBoxLayout()
            title = QLabel(summary.display_name)
            title.setProperty("ssRole", "sectionTitle")
            top.addWidget(title)
            src_txt = f"Key: {summary.masked_last4} ({summary.key_source})" if summary.has_key else "No key saved"
            key_badge = Badge(src_txt, "success" if summary.has_key else "warn")
            top.addWidget(key_badge)
            status_badge = Badge("Not tested", "neutral")
            top.addWidget(status_badge)
            top.addStretch(1)

            consent_cb = QCheckBox("Allow sending audio to this provider")
            consent_cb.setChecked(summary.allowed)
            consent_cb.toggled.connect(lambda checked, p=pid: self._on_consent_toggled(p, checked))
            top.addWidget(consent_cb)
            card.body_layout.addLayout(top)

            # Privacy note + retention link
            priv_row = QHBoxLayout()
            priv_lbl = QLabel(f"Sent: audio chunks only (no names, embeddings, or metadata). {summary.data_retention_note}")
            priv_lbl.setWordWrap(True)
            priv_lbl.setProperty("ssRole", "hint")
            priv_row.addWidget(priv_lbl, 1)
            if summary.data_retention_url:
                lnk = SecondaryButton("Retention policy")
                lnk.clicked.connect(lambda _c=False, u=summary.data_retention_url: QDesktopServices.openUrl(QUrl(u)))
                priv_row.addWidget(lnk)
            card.body_layout.addLayout(priv_row)

            # Key entry row
            krow = QHBoxLayout()
            key_edit = QLineEdit()
            key_edit.setEchoMode(QLineEdit.EchoMode.Password)
            key_edit.setPlaceholderText(
                f"Enter new {summary.display_name} API key (masked after save)..."
            )
            btn_save = PrimaryButton("Save Key")
            btn_save.clicked.connect(lambda _c=False, p=pid, e=key_edit: self._on_save_key(p, e))
            btn_remove = DangerButton("Remove")
            btn_remove.setEnabled(summary.key_source == "dpapi")
            btn_remove.clicked.connect(lambda _c=False, p=pid: self._on_remove_key(p))
            btn_test = SecondaryButton("Test")
            btn_test.clicked.connect(lambda _c=False, p=pid, dg=summary.is_grpc: self._on_test_provider(p, deep=dg))
            krow.addWidget(key_edit, 1)
            krow.addWidget(btn_save)
            krow.addWidget(btn_remove)
            krow.addWidget(btn_test)
            card.body_layout.addLayout(krow)

            # Optional Deepgram India endpoint picker
            if pid == "deepgram":
                eprow = QHBoxLayout()
                eprow.addWidget(QLabel("Region endpoint:"))
                ep_combo = QComboBox()
                ep_combo.addItem("Global (https://api.deepgram.com/v1)", "https://api.deepgram.com/v1")
                ep_combo.addItem("India — Hyderabad (https://api.in.deepgram.com/v1)", "https://api.in.deepgram.com/v1")
                idx = ep_combo.findData(summary.endpoint)
                if idx >= 0:
                    ep_combo.setCurrentIndex(idx)
                ep_combo.currentIndexChanged.connect(
                    lambda _i, p=pid, c=ep_combo: self.controller.set_endpoint(p, str(c.currentData() or ""))
                )
                eprow.addWidget(ep_combo, 1)
                eprow.addStretch(1)
                card.body_layout.addLayout(eprow)

            self._cards_widgets[pid] = {
                "key_badge": key_badge,
                "status_badge": status_badge,
                "consent_cb": consent_cb,
                "key_edit": key_edit,
                "btn_remove": btn_remove,
                "btn_test": btn_test,
            }
            self._body_lay.addWidget(card)

    def _build_fallback_section(self) -> None:
        card = Card(padding=SPACE["md"])
        card.body_layout.addWidget(
            SectionHeader(
                "Fallback Order (If Selected Provider Fails)",
                "Restricted to allowed providers only. Always ends with Local Whisper (nothing sent to cloud).",
            )
        )
        self._fb_list = QListWidget()
        self._fb_list.setMaximumHeight(130)
        card.body_layout.addWidget(self._fb_list)

        fb_btns = QHBoxLayout()
        self._fb_add_combo = QComboBox()
        btn_add = SecondaryButton("Add Allowed")
        btn_add.clicked.connect(self._on_fb_add)
        btn_up = SecondaryButton("Up")
        btn_up.clicked.connect(lambda: self._on_fb_move(-1))
        btn_down = SecondaryButton("Down")
        btn_down.clicked.connect(lambda: self._on_fb_move(1))
        btn_del = SecondaryButton("Remove")
        btn_del.clicked.connect(self._on_fb_remove)
        fb_btns.addWidget(self._fb_add_combo, 1)
        fb_btns.addWidget(btn_add)
        fb_btns.addWidget(btn_up)
        fb_btns.addWidget(btn_down)
        fb_btns.addWidget(btn_del)
        card.body_layout.addLayout(fb_btns)
        self._body_lay.addWidget(card)
        self._refresh_fallback_ui()

    def _refresh_fallback_ui(self) -> None:
        self._fb_list.clear()
        for qid in self.controller.get_fallback_order():
            suffix = " (offline, always final)" if qid == LOCAL_FALLBACK_MODEL_ID else ""
            self._fb_list.addItem(f"{qid}{suffix}")
        self._fb_add_combo.clear()
        for qid, label in self.controller.available_fallback_candidates():
            self._fb_add_combo.addItem(label, qid)

    def _on_consent_toggled(self, provider_id: str, checked: bool) -> None:
        self.controller.set_allowed(provider_id, checked)
        self._refresh_fallback_ui()
        state = "enabled" if checked else "disabled"
        self.banner.set_message(f"Audio sharing {state} for {provider_id}.", "info" if checked else "warn")

    def _on_save_key(self, provider_id: str, edit: QLineEdit) -> None:
        raw = edit.text().strip()
        if not raw:
            self.banner.set_message("Paste an API key before clicking Save Key.", "warn")
            return
        m4 = self.controller.save_key(provider_id, raw)
        edit.clear()  # never retain plaintext key in widget memory
        w = self._cards_widgets[provider_id]
        w["key_badge"].setText(f"Key: {m4} (dpapi)")
        w["key_badge"].set_kind("success")
        w["btn_remove"].setEnabled(True)
        self.banner.set_message(f"Saved {provider_id} key encrypted with Windows DPAPI ({m4}).", "success")

    def _on_remove_key(self, provider_id: str) -> None:
        self.controller.remove_key(provider_id)
        w = self._cards_widgets[provider_id]
        summaries = {s.provider_id: s for s in self.controller.list_provider_summaries()}
        s = summaries.get(provider_id)
        if s and s.has_key:
            w["key_badge"].setText(f"Key: {s.masked_last4} ({s.key_source})")
            w["key_badge"].set_kind("success")
        else:
            w["key_badge"].setText("No key saved")
            w["key_badge"].set_kind("warn")
        w["btn_remove"].setEnabled(bool(s and s.key_source == "dpapi"))
        self.banner.set_message(f"Removed saved DPAPI key for {provider_id}.", "info")

    def _on_test_provider(self, provider_id: str, deep: bool = False) -> Optional[AsyncTask]:
        w = self._cards_widgets[provider_id]
        w["btn_test"].setEnabled(False)
        w["status_badge"].setText("Testing...")
        w["status_badge"].set_kind("neutral")
        task = AsyncTask(self.controller.worker_test_provider, provider_id, deep, token=CancellationToken())
        task.signals.result.connect(lambda res, p=provider_id: self._on_test_done(p, res))
        task.signals.error.connect(lambda msg, p=provider_id: self._on_test_error(p, msg))
        self._tasks.append(task)
        self._pool.start(task)
        return task

    def _on_test_done(self, provider_id: str, res: AvailabilityResult) -> None:
        w = self._cards_widgets.get(provider_id)
        if w:
            w["btn_test"].setEnabled(True)
            w["status_badge"].setText(res.label)
            w["status_badge"].set_kind(_status_badge_kind(res.status))
        kind = "success" if res.status == AvailabilityStatus.AVAILABLE else "warn"
        self.banner.set_message(f"{provider_id}: {res.label} — {res.reason}", kind)

    def _on_test_error(self, provider_id: str, msg: str) -> None:
        w = self._cards_widgets.get(provider_id)
        if w:
            w["btn_test"].setEnabled(True)
            w["status_badge"].setText("Error")
            w["status_badge"].set_kind("error")
        self.banner.set_message(f"{provider_id}: {msg}", "error")

    def _current_fb_ids(self) -> list[str]:
        return [
            self._fb_list.item(i).text().split(" (", 1)[0].strip()
            for i in range(self._fb_list.count())
        ]

    def _on_fb_add(self) -> None:
        qid = str(self._fb_add_combo.currentData() or "").strip()
        if not qid:
            return
        order = self._current_fb_ids()
        if qid not in order:
            order.insert(max(0, len(order) - 1), qid)
        self.controller.set_fallback_order(order)
        self._refresh_fallback_ui()

    def _on_fb_move(self, delta: int) -> None:
        row = self._fb_list.currentRow()
        if row < 0:
            return
        order = self._current_fb_ids()
        if order[row] == LOCAL_FALLBACK_MODEL_ID:
            return  # local fallback stays permanently last
        new_row = max(0, min(len(order) - 2, row + delta))
        if new_row == row:
            return
        item = order.pop(row)
        order.insert(new_row, item)
        self.controller.set_fallback_order(order)
        self._refresh_fallback_ui()
        self._fb_list.setCurrentRow(new_row)

    def _on_fb_remove(self) -> None:
        row = self._fb_list.currentRow()
        if row < 0:
            return
        order = self._current_fb_ids()
        if order[row] == LOCAL_FALLBACK_MODEL_ID:
            return
        order.pop(row)
        self.controller.set_fallback_order(order)
        self._refresh_fallback_ui()

    def closeEvent(self, event) -> None:  # noqa: N802
        for w in self._cards_widgets.values():
            w["key_edit"].clear()
        for t in self._tasks:
            t.cancel()
        super().closeEvent(event)
