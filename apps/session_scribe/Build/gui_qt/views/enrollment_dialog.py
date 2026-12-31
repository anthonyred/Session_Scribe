"""
gui_qt/views/enrollment_dialog.py

Phase Q4 / Q4.1 Voice Profile Enrollment Dialog (Qt Widgets, widgets only).
Supports:
  - Initial enrollment (3-5 samples, consent required, hold-out metadata).
  - B1: Automatic best-sample selection (search window, light scoring filter,
        ranked proposal list with SNR/score/verdict, in-memory Preview, Approve,
        Reject, Swap next candidate, manual range fallback).
  - B2: Add samples to an existing person (pre-selected spk_id, additive only,
        no TOTP or quarantine delay, soft limit 10 / hard max 25, different-speaker
        < 0.65 & duplicate >= 0.82 safety warnings, encrypted event/note metadata).
"""

from __future__ import annotations

import os
import sys
from typing import Any, Callable, Optional, Tuple

from PySide6.QtCore import QThreadPool, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from scribe_core.enrollment_manager import EnrollmentSession
from scribe_core.multi_speaker import ALLOWED_ROLES
from scribe_core.sample_selector import SampleCandidate, SelectionResult
from scribe_core.voice_quality_checker import QualityCheckResult

from ..controllers.enrollment_controller import EnrollmentController, format_time_mmss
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
    TextField,
)


def _play_wav_in_memory(wav_bytes: bytes) -> Tuple[bool, str]:
    """Play in-memory WAV bytes without touching disk (Windows winsound async)."""
    if not wav_bytes:
        return False, "No audio buffer available to preview."
    if sys.platform == "win32":
        try:
            import winsound

            winsound.PlaySound(wav_bytes, winsound.SND_MEMORY | winsound.SND_ASYNC)
            return True, "Playing in-memory preview..."
        except Exception as exc:
            return False, f"Preview unavailable: {exc}"
    return False, "In-memory preview is only available on Windows."


class VoiceProfileEnrollmentDialog(QDialog):
    """Multi-sample voice enrollment & add-samples wizard for Vault v2."""

    def __init__(
        self,
        controller: EnrollmentController,
        parent: Optional[QWidget] = None,
        existing_spk_id: Optional[str] = None,
        event_name: str = "",
        preview_fn: Optional[Callable[[bytes], Tuple[bool, str]]] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.existing_spk_id = existing_spk_id
        self.session: Optional[EnrollmentSession] = None
        self.selection: Optional[SelectionResult] = None
        self.success = False
        self.preview_active = False
        self._preview_fn = preview_fn or _play_wav_in_memory
        self._pool = QThreadPool.globalInstance()
        self._active_task: Optional[AsyncTask] = None
        self._pending_borderline_report: Optional[QualityCheckResult] = None
        self._pending_borderline_path: str = ""
        self._pending_borderline_range: Optional[Tuple[float, float]] = None
        self._different_speaker_flagged = False

        if existing_spk_id:
            self.setWindowTitle("Add Voice Samples to Existing Profile — Vault v2")
            if controller.is_vault_unlocked():
                self.session = controller.start_add_samples_session(existing_spk_id, event_name=event_name)
        else:
            self.setWindowTitle("Voice Profile Enrollment — Vault v2")

        self.setMinimumSize(780, 680)
        self.resize(920, 860)
        self.setWindowFlags(
            (self.windowFlags() | Qt.WindowType.WindowCloseButtonHint | Qt.WindowType.WindowMaximizeButtonHint)
            & ~Qt.WindowType.WindowContextHelpButtonHint
        )

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll, 1)

        body = QWidget()
        scroll.setWidget(body)
        lay = QVBoxLayout(body)
        lay.setContentsMargins(SPACE["lg"], SPACE["lg"], SPACE["lg"], SPACE["lg"])
        lay.setSpacing(SPACE["md"])

        # Card 1: Identity & Consent (or Add-to-Existing header)
        c_id = Card()
        if existing_spk_id:
            existing_n = controller.get_existing_sample_count(existing_spk_id)
            disp_name = self.session.full_name if self.session else existing_spk_id
            c_id.body_layout.addWidget(
                SectionHeader(
                    f"1. Adding Samples to: {disp_name}",
                    f"Existing samples: {existing_n} (soft limit {controller.SOFT_MAX_SAMPLES}, hard max {controller.HARD_MAX_SAMPLES}).",
                )
            )
            self.mode_banner = Banner(
                "Additive only — no TOTP or quarantine delay required. Each new sample is checked against the existing voice profile.",
                "info",
            )
            c_id.body_layout.addWidget(self.mode_banner)
            meta_row = QHBoxLayout()
            self.event_field = TextField("Event / Session (opt)", "e.g. Summit 2026")
            if event_name:
                self.event_field.setText(event_name)
            self.note_field = TextField("Sample Note (opt)", "e.g. lapel mic, outdoor")
            meta_row.addWidget(self.event_field)
            meta_row.addWidget(self.note_field)
            c_id.body_layout.addLayout(meta_row)
            self.name_field = TextField("Speaker Name", "")
            self.name_field.setText(disp_name)
            self.name_field.hide()
            self.role_combo = QComboBox()
            self.role_combo.addItems(list(ALLOWED_ROLES))
            self.role_combo.hide()
            self.consent_check = QCheckBox()
            self.consent_check.setChecked(True)
            self.consent_check.hide()
        else:
            c_id.body_layout.addWidget(SectionHeader("1. Speaker Identity & Consent", "Consent is recorded with UTC timestamp in Zone 1."))
            id_row = QHBoxLayout()
            self.name_field = TextField("Speaker Name", "Full name (kept encrypted in Vault)")
            self.role_combo = QComboBox()
            self.role_combo.addItems(list(ALLOWED_ROLES))
            id_row.addWidget(self.name_field, 2)
            role_wrap = QVBoxLayout()
            rl = QLabel("Default Role")
            rl.setProperty("ssRole", "fieldLabel")
            role_wrap.addWidget(rl)
            role_wrap.addWidget(self.role_combo)
            sp = QLabel("")
            sp.setFixedHeight(20)
            role_wrap.addWidget(sp)
            id_row.addLayout(role_wrap, 1)
            c_id.body_layout.addLayout(id_row)
            self.event_field = TextField("Event / Session (opt)", "e.g. Summit 2026")
            if event_name:
                self.event_field.setText(event_name)
            self.note_field = TextField("Sample Note (opt)", "Optional encrypted metadata")
            meta_row = QHBoxLayout()
            meta_row.addWidget(self.event_field)
            meta_row.addWidget(self.note_field)
            c_id.body_layout.addLayout(meta_row)
            self.consent_check = QCheckBox("I confirm permission/consent has been noted for storing this voice profile.")
            self.consent_check.stateChanged.connect(self._refresh_commit_state)
            c_id.body_layout.addWidget(self.consent_check)
        lay.addWidget(c_id)

        # Card 2: Auto-Select Best Samples OR Manual Sample Inspection
        c_imp = Card()
        c_imp.body_layout.addWidget(SectionHeader("2. Propose Best Samples or Inspect Manual Range", "In-memory FFmpeg extraction — zero plaintext audio touches disk."))
        path_row = QHBoxLayout()
        self.media_field = TextField("Media File", "Select .mp4 / .mov / .wav")
        self.btn_browse = SecondaryButton("Browse...")
        self.btn_browse.clicked.connect(self._on_browse)
        path_row.addWidget(self.media_field, 1)
        path_row.addWidget(self.btn_browse)
        c_imp.body_layout.addLayout(path_row)

        tr_row = QHBoxLayout()
        self.start_field = TextField("Start / Search Window Start (s, opt)", "e.g. 0")
        self.end_field = TextField("End / Search Window End (s, opt)", "e.g. 180")
        tr_row.addWidget(self.start_field)
        tr_row.addWidget(self.end_field)
        c_imp.body_layout.addLayout(tr_row)

        self.chk_light_filter = QCheckBox("Use optional light high-pass filter for scoring only (stored audio stays unmodified)")
        c_imp.body_layout.addWidget(self.chk_light_filter)

        self.progress_bar = ProgressBar("Idle — ready to propose or inspect samples")
        c_imp.body_layout.addWidget(self.progress_bar)

        act_row = QHBoxLayout()
        self.btn_propose = PrimaryButton("Auto-Select Best Samples")
        self.btn_propose.clicked.connect(self.run_propose_samples)
        self.btn_inspect = SecondaryButton("Inspect Manual Range")
        self.btn_inspect.clicked.connect(self.run_inspect)
        self.btn_override = SecondaryButton("Override (Borderline)")
        self.btn_override.setEnabled(False)
        self.btn_override.clicked.connect(self.run_override_stage)
        self.btn_cancel_task = DangerButton("Cancel")
        self.btn_cancel_task.setEnabled(False)
        self.btn_cancel_task.clicked.connect(self.cancel_active_task)
        act_row.addWidget(self.btn_propose)
        act_row.addWidget(self.btn_inspect)
        act_row.addWidget(self.btn_override)
        act_row.addWidget(self.btn_cancel_task)
        act_row.addStretch(1)
        c_imp.body_layout.addLayout(act_row)

        # Ranked proposal list (B1)
        self.proposal_list = QListWidget()
        self.proposal_list.setMinimumHeight(105)
        self.proposal_list.currentRowChanged.connect(lambda _r: self._sync_proposal_buttons())
        c_imp.body_layout.addWidget(self.proposal_list)

        prop_btn_row = QHBoxLayout()
        self.btn_preview = SecondaryButton("Preview Audio")
        self.btn_preview.setEnabled(False)
        self.btn_preview.clicked.connect(self.preview_selected_candidate)
        self.btn_approve_prop = PrimaryButton("Approve && Stage")
        self.btn_approve_prop.setEnabled(False)
        self.btn_approve_prop.clicked.connect(self.approve_selected_candidate)
        self.btn_reject_prop = SecondaryButton("Reject")
        self.btn_reject_prop.setEnabled(False)
        self.btn_reject_prop.clicked.connect(self.reject_selected_candidate)
        self.btn_swap_prop = SecondaryButton("Swap Next")
        self.btn_swap_prop.setEnabled(False)
        self.btn_swap_prop.clicked.connect(self.swap_selected_candidate)
        prop_btn_row.addWidget(self.btn_preview)
        prop_btn_row.addWidget(self.btn_approve_prop)
        prop_btn_row.addWidget(self.btn_reject_prop)
        prop_btn_row.addWidget(self.btn_swap_prop)
        prop_btn_row.addStretch(1)
        c_imp.body_layout.addLayout(prop_btn_row)

        self.verdict_banner = Banner("Choose a clip and click 'Auto-Select Best Samples' or 'Inspect Manual Range'.", "info")
        c_imp.body_layout.addWidget(self.verdict_banner)

        self.warning_banner = Banner("", "warn")
        self.warning_banner.hide()
        c_imp.body_layout.addWidget(self.warning_banner)

        self.confirm_diff_check = QCheckBox("I confirm this is the same person despite the low similarity warning (< 0.65).")
        self.confirm_diff_check.hide()
        self.confirm_diff_check.stateChanged.connect(self._refresh_commit_state)
        c_imp.body_layout.addWidget(self.confirm_diff_check)
        lay.addWidget(c_imp)

        # Card 3: Staged Samples & Commit
        c_smp = Card()
        if existing_spk_id:
            hdr_sub = f"Soft limit {self.controller.SOFT_MAX_SAMPLES} samples/person (hard max {self.controller.HARD_MAX_SAMPLES})."
        else:
            hdr_sub = f"Minimum {self.controller.MIN_SAMPLES} approved samples required (max {self.controller.MAX_SAMPLES})."
        c_smp.body_layout.addWidget(SectionHeader("3. Approved Samples & Vault Commit", hdr_sub))
        self.progress_summary = QLabel("Approved: 0  |  Total Speech: 0.0 s")
        self.progress_summary.setProperty("ssRole", "fieldLabel")
        c_smp.body_layout.addWidget(self.progress_summary)
        self.sample_list = QListWidget()
        self.sample_list.setMinimumHeight(96)
        c_smp.body_layout.addWidget(self.sample_list)
        lay.addWidget(c_smp)

        # Footer
        footer = QHBoxLayout()
        footer.setContentsMargins(SPACE["lg"], SPACE["sm"], SPACE["lg"], SPACE["md"])
        footer.addStretch(1)
        self.btn_close = SecondaryButton("Close")
        self.btn_close.clicked.connect(self.reject)
        commit_label = "Add Approved Samples to Profile" if existing_spk_id else "Commit && Enrol in Vault"
        self.btn_commit = PrimaryButton(commit_label)
        self.btn_commit.setEnabled(False)
        self.btn_commit.clicked.connect(self.run_commit)
        footer.addWidget(self.btn_close)
        footer.addWidget(self.btn_commit)
        outer.addLayout(footer)
        self._refresh_samples_ui()

    def _on_browse(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Select Audio or Video Sample", "", "Media (*.mp4 *.mov *.mkv *.wav *.mp3 *.m4a);;All Files (*.*)"
        )
        if chosen:
            self.media_field.setText(os.path.normpath(chosen))

    def _parse_time_range(self) -> Optional[Tuple[float, float]]:
        s_txt = self.start_field.text().strip()
        e_txt = self.end_field.text().strip()
        if not s_txt and not e_txt:
            return None
        return (float(s_txt or 0.0), float(e_txt))

    def _ensure_session(self) -> Optional[EnrollmentSession]:
        if self.session is not None:
            if not self.existing_spk_id:
                self.session.consent_noted = self.consent_check.isChecked()
            return self.session
        name = self.name_field.text().strip()
        if not name:
            self.name_field.set_error("Speaker name is required.")
            return None
        self.name_field.set_error("")
        self.session = self.controller.start_session(
            full_name=name,
            roles=[self.role_combo.currentText()],
            consent_noted=self.consent_check.isChecked(),
        )
        self.session.event_name = self.event_field.text().strip()
        return self.session

    def _refresh_proposals_ui(self) -> None:
        self.proposal_list.clear()
        if self.selection is None:
            self._sync_proposal_buttons()
            return
        for c in self.selection.selected:
            state = "APPROVED" if c.approved_by_user else ("REJECTED" if c.rejected_by_user else "PROPOSED")
            rng = f"{format_time_mmss(c.start_sec)}–{format_time_mmss(c.end_sec)}"
            self.proposal_list.addItem(
                f"#{c.rank}  {rng}  |  Score {c.score:.0f}  |  {c.verdict}  |  SNR {c.snr_db:.1f} dB  |  [{state}]"
            )
        if self.selection.selected and self.proposal_list.currentRow() < 0:
            self.proposal_list.setCurrentRow(0)
        self._sync_proposal_buttons()

    def _sync_proposal_buttons(self) -> None:
        row = self.proposal_list.currentRow()
        has_sel = self.selection is not None and 0 <= row < len(self.selection.selected)
        cand = self.selection.selected[row] if has_sel else None  # type: ignore[union-attr]
        self.btn_preview.setEnabled(bool(cand is not None and cand.wav_bytes))
        self.btn_approve_prop.setEnabled(bool(cand is not None and not cand.approved_by_user))
        self.btn_reject_prop.setEnabled(bool(cand is not None and not cand.rejected_by_user))
        self.btn_swap_prop.setEnabled(bool(has_sel and self.selection and self.selection.backup_candidates))

    def _refresh_samples_ui(self) -> None:
        self.sample_list.clear()
        if self.session is None:
            cap = self.controller.SOFT_MAX_SAMPLES if self.existing_spk_id else self.controller.MAX_SAMPLES
            self.progress_summary.setText(f"Approved: 0 / {cap}  |  Total Speech: 0.0 s")
            self._refresh_commit_state()
            return
        for s in self.session.samples:
            tag = "OVERRIDDEN" if s.is_borderline_accepted else ("APPROVED" if s.approved_by_user else "PENDING")
            cons = " [different-speaker warning]" if s.is_inconsistent else ""
            tr_txt = f"{format_time_mmss(s.time_range[0])}–{format_time_mmss(s.time_range[1])}" if s.time_range else "full"
            self.sample_list.addItem(
                f"#{s.sample_index}  {os.path.basename(s.source_path)} ({tr_txt})  |  {s.quality_report.speech_duration_sec:.1f} s  |  {tag}{cons}"
            )
        if self.existing_spk_id:
            prev_n = self.controller.get_existing_sample_count(self.existing_spk_id)
            tot_n = prev_n + self.session.approved_sample_count
            self.progress_summary.setText(
                f"New approved: {self.session.approved_sample_count}  |  Profile total: {tot_n} / {self.controller.SOFT_MAX_SAMPLES} soft ({self.controller.HARD_MAX_SAMPLES} hard)  |  Added Speech: {self.session.total_speech_duration:.1f} s"
            )
        else:
            self.progress_summary.setText(
                f"Approved: {self.session.approved_sample_count} / {self.controller.MAX_SAMPLES}  |  Total Speech: {self.session.total_speech_duration:.1f} s"
            )
        warns = []
        if self.session.duplicate_warning:
            warns.append(self.session.duplicate_warning)
        if self.session.soft_limit_warning:
            warns.append(self.session.soft_limit_warning)
        if any(s.is_inconsistent for s in self.session.samples):
            warns.append("Different-speaker / consistency warning: one or more samples have cosine similarity < 0.65.")
            self._different_speaker_flagged = True
            self.confirm_diff_check.show()
        else:
            self._different_speaker_flagged = False
            self.confirm_diff_check.hide()
        if warns:
            self.warning_banner.set_message(" | ".join(warns), "warn")
            self.warning_banner.show()
        else:
            self.warning_banner.hide()
        self._refresh_commit_state()

    def _refresh_commit_state(self) -> None:
        if self.session is not None and not self.existing_spk_id:
            self.session.consent_noted = self.consent_check.isChecked()
        can = self.controller.can_commit(self.session)
        if self._different_speaker_flagged and not self.confirm_diff_check.isChecked():
            can = False
        self.btn_commit.setEnabled(can)

    def run_propose_samples(self) -> Optional[AsyncTask]:
        media = self.media_field.text().strip()
        if not media:
            self.media_field.set_error("Choose a media file first.")
            return None
        self.media_field.set_error("")
        try:
            tr = self._parse_time_range()
        except ValueError:
            self.verdict_banner.set_message("Invalid search window seconds.", "error")
            return None

        self.cancel_active_task()
        self.btn_propose.setEnabled(False)
        self.btn_inspect.setEnabled(False)
        self.btn_cancel_task.setEnabled(True)
        self.progress_bar.set_progress(5, "Extracting audio in memory...")

        task = AsyncTask(
            self.controller.worker_propose_samples,
            media,
            tr,
            self.controller.DEFAULT_PROPOSALS,
            self.chk_light_filter.isChecked(),
            True,
            token=CancellationToken(),
        )
        task.signals.progress.connect(lambda p, st: self.progress_bar.set_progress(p, st))
        task.signals.result.connect(self._on_proposals_ready)
        task.signals.error.connect(lambda msg: self.verdict_banner.set_message(msg, "error"))
        task.signals.cancelled.connect(lambda: self.verdict_banner.set_message("Auto-selection cancelled.", "warn"))
        task.signals.finished.connect(self._on_task_finished)
        self._active_task = task
        self._pool.start(task)
        return task

    def _on_proposals_ready(self, sel: SelectionResult) -> None:
        self.selection = sel
        self._refresh_proposals_ui()
        if sel.selected:
            f_note = ""
            if sel.filter_changed_selection is not None:
                f_note = " (scoring filter changed selection)" if sel.filter_changed_selection else " (scoring filter unchanged selection)"
            self.verdict_banner.set_message(
                f"Proposed {len(sel.selected)} non-overlapping sample(s) from {sel.dominant_speaker}; "
                f"{sel.rejected_count} window(s) rejected.{f_note} Review and approve each explicitly.",
                "info",
            )
        else:
            why = "; ".join(sel.rejected_reasons) or "No clean speech windows found."
            self.verdict_banner.set_message(f"No proposals found: {why}", "warn")

    def preview_selected_candidate(self) -> None:
        row = self.proposal_list.currentRow()
        if self.selection is None or not (0 <= row < len(self.selection.selected)):
            return
        cand = self.selection.selected[row]
        ok, msg = self._preview_fn(cand.wav_bytes)
        self.preview_active = ok
        self.verdict_banner.set_message(
            f"Preview #{cand.rank} ({format_time_mmss(cand.start_sec)}–{format_time_mmss(cand.end_sec)}): {msg}",
            "info" if ok else "warn",
        )

    def approve_selected_candidate(self) -> None:
        sess = self._ensure_session()
        row = self.proposal_list.currentRow()
        if sess is None or self.selection is None or not (0 <= row < len(self.selection.selected)):
            return
        cand = self.selection.selected[row]
        res = self.controller.approve_candidate(
            sess,
            cand,
            event_name=self.event_field.text().strip(),
            note=self.note_field.text().strip(),
        )
        kind = "warn" if (res.get("different_speaker_warning") or res.get("duplicate_warning") or res.get("soft_limit_warning")) else ("success" if res.get("ok") else "error")
        self.verdict_banner.set_message(res.get("message", ""), kind)
        self._refresh_proposals_ui()
        self._refresh_samples_ui()

    def reject_selected_candidate(self) -> None:
        row = self.proposal_list.currentRow()
        if self.selection is None or not (0 <= row < len(self.selection.selected)):
            return
        self.selection.selected[row].rejected_by_user = True
        self._refresh_proposals_ui()

    def swap_selected_candidate(self) -> None:
        row = self.proposal_list.currentRow()
        if self.selection is None or not (0 <= row < len(self.selection.selected)):
            return
        rep = self.controller.swap_candidate(self.selection, row)
        if rep is not None:
            self.verdict_banner.set_message(
                f"Swapped in next candidate ({format_time_mmss(rep.start_sec)}–{format_time_mmss(rep.end_sec)}, score {rep.score:.0f}).",
                "info",
            )
            self._refresh_proposals_ui()

    def run_inspect(self) -> Optional[AsyncTask]:
        sess = self._ensure_session()
        media = self.media_field.text().strip()
        if sess is None:
            return None
        if not media:
            self.media_field.set_error("Choose a media file first.")
            return None
        self.media_field.set_error("")
        try:
            tr = self._parse_time_range()
        except ValueError:
            self.verdict_banner.set_message("Invalid start/end seconds.", "error")
            return None

        self.cancel_active_task()
        self.btn_propose.setEnabled(False)
        self.btn_inspect.setEnabled(False)
        self.btn_override.setEnabled(False)
        self.btn_cancel_task.setEnabled(True)
        self.progress_bar.set_progress(5, "Extracting audio...")
        self._pending_borderline_report = None

        task = AsyncTask(
            self.controller.worker_inspect_sample,
            sess,
            media,
            tr,
            token=CancellationToken(),
        )
        task.signals.progress.connect(lambda p, st: self.progress_bar.set_progress(p, st))
        task.signals.result.connect(lambda res: self._on_inspect_result(res, media, tr))
        task.signals.error.connect(lambda msg: self.verdict_banner.set_message(msg, "error"))
        task.signals.cancelled.connect(lambda: self.verdict_banner.set_message("Inspection cancelled.", "warn"))
        task.signals.finished.connect(self._on_task_finished)
        self._active_task = task
        self._pool.start(task)
        return task

    def _on_inspect_result(self, res: dict, media: str, tr: Optional[Tuple[float, float]]) -> None:
        kind_map = {"success": "success", "warning": "warn", "error": "error"}
        self.verdict_banner.set_message(res.get("report_text", ""), kind_map.get(res.get("kind", "info"), "info"))
        rep: Optional[QualityCheckResult] = res.get("report")
        if rep is not None and rep.is_borderline and not res.get("ok"):
            self._pending_borderline_report = rep
            self._pending_borderline_path = media
            self._pending_borderline_range = tr
            self.btn_override.setEnabled(True)
        else:
            self.btn_override.setEnabled(False)
        self._refresh_samples_ui()

    def run_override_stage(self) -> Optional[AsyncTask]:
        if self.session is None or not self._pending_borderline_path:
            return None
        self.btn_override.setEnabled(False)
        self.btn_cancel_task.setEnabled(True)
        task = AsyncTask(
            self.controller.worker_stage_override,
            self.session,
            self._pending_borderline_path,
            self._pending_borderline_range,
            token=CancellationToken(),
        )
        task.signals.progress.connect(lambda p, st: self.progress_bar.set_progress(p, st))
        task.signals.result.connect(
            lambda res: (
                self.verdict_banner.set_message(res[1], "warn" if res[0] else "error"),
                self._refresh_samples_ui(),
            )
        )
        task.signals.finished.connect(self._on_task_finished)
        self._active_task = task
        self._pool.start(task)
        return task

    def run_commit(self) -> Optional[AsyncTask]:
        if self.session is None:
            return None
        if self._different_speaker_flagged and not self.confirm_diff_check.isChecked():
            self.verdict_banner.set_message("Confirm the different-speaker checkbox before committing.", "warn")
            return None
        if not self.controller.can_commit(self.session):
            return None
        self.btn_commit.setEnabled(False)
        self.btn_commit.setText("Committing...")
        task = AsyncTask(
            self.controller.worker_commit,
            self.session,
            self.event_field.text().strip(),
            self.note_field.text().strip(),
            self.confirm_diff_check.isChecked(),
            token=CancellationToken(),
        )
        task.signals.progress.connect(lambda p, st: self.progress_bar.set_progress(p, st))
        task.signals.result.connect(self._on_commit_result)
        task.signals.error.connect(lambda msg: self.verdict_banner.set_message(msg, "error"))
        task.signals.finished.connect(self._on_commit_finished)
        self._active_task = task
        self._pool.start(task)
        return task

    def _on_commit_result(self, res: Tuple[bool, str]) -> None:
        ok, msg = res
        if ok:
            self.success = True
            self.verdict_banner.set_message(msg, "success")
            self.accept()
        else:
            self.verdict_banner.set_message(msg, "error")

    def _on_commit_finished(self) -> None:
        if self.isVisible():
            self.btn_commit.setText("Add Approved Samples to Profile" if self.existing_spk_id else "Commit && Enrol in Vault")
            self._refresh_commit_state()

    def _on_task_finished(self) -> None:
        self.btn_propose.setEnabled(True)
        self.btn_inspect.setEnabled(True)
        self.btn_cancel_task.setEnabled(False)

    def cancel_active_task(self) -> None:
        if self._active_task is not None:
            self._active_task.cancel()
        self.controller.release_gpu()

    def reject(self) -> None:
        self.cancel_active_task()
        super().reject()

    def closeEvent(self, event) -> None:
        self.cancel_active_task()
        super().closeEvent(event)
