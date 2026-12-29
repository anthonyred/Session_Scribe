"""
gui/enrollment_dialog.py
Interactive Voice Profile Enrollment Dialog for Session Scribe Vault v2.

Features:
- Vault Unlocked Guard: Only opens and operates while Voice Vault is confirmed unlocked.
- Step 1: Real Name and mandatory auditable consent confirmation (dynamically wrapped).
- Step 2: Multi-sample import (audio/video files) with optional time range (start/end seconds).
- Step 3: Background-threaded inspection via Queue + after() polling (zero UI freeze),
  permanently reserved stage progress bar & Cancel button, and explicit plain-language
  quality report (speech seconds, SNR dB, overlap seconds, secondary-speaker seconds,
  and clear Pass / Borderline / Fail reason).
- Step 4: Cross-sample consistency and duplicate-profile warning banner.
- Step 5: Per-sample user approval gate and target tracker (3-5 samples, 2-3 minutes total).
- Step 6: Secure dual-zone commitment into Vault v2.

UI Guarantees:
- Build once, update in place (zero rebuild on resize or theme events; permanently
  reserved progress & quality slots prevent layout jumps).
- Design System v2 tokens (WCAG AA contrast).
- Zero plaintext audio or secrets written to disk or clipboard.
"""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from typing import Optional, Callable

from gui import theme
from scribe_core.enrollment_manager import (
    EnrollmentManager,
    EnrollmentSession,
    MIN_ENROLLMENT_SAMPLES,
    MAX_ENROLLMENT_SAMPLES,
)
from scribe_core.voice_quality_checker import QualityCheckResult


def compute_secondary_speaker_seconds(report: QualityCheckResult) -> float:
    """Return total speech seconds attributed to speakers other than the primary speaker."""
    if not report or not report.speaker_breakdown or len(report.speaker_breakdown) < 2:
        return 0.0
    times = sorted(float(v) for v in report.speaker_breakdown.values())
    return float(sum(times[:-1]))


def format_quality_metrics_report(
    ok: bool,
    msg: str,
    report: Optional[QualityCheckResult],
) -> tuple[str, str]:
    """
    Format the plain-language Inspect report showing exact numbers and verdict reason.
    Returns (formatted_text, semantic_kind) where semantic_kind in ('success', 'warning', 'error').
    """
    if report is None:
        return (f"Result: FAIL — {msg}", "error")

    speech_s = float(report.speech_duration_sec)
    snr_db = float(report.snr_db)
    overlap_s = float(report.overlap_duration_sec)
    secondary_s = compute_secondary_speaker_seconds(report)

    numbers_line = (
        f"Speech: {speech_s:.1f} s  |  SNR: {snr_db:.1f} dB  |  "
        f"Overlap: {overlap_s:.1f} s  |  Secondary speaker: {secondary_s:.1f} s"
    )

    if ok and report.verdict == "CLEAR_PASS":
        reason = (
            f"1 speaker detected with {speech_s:.1f} s speech (>= 10.0 s minimum) "
            f"and {snr_db:.1f} dB SNR (>= 12.0 dB threshold)"
        )
        return (
            f"Verdict: PASS — Clear sample ready to stage.\n"
            f"Why: {reason}.\n{numbers_line}",
            "success",
        )

    if report.is_borderline:
        reason = report.failure_reason or "; ".join(report.borderline_reasons) or "Borderline threshold condition"
        if ok:
            return (
                f"Verdict: BORDERLINE (Overridden) — {reason}.\n{numbers_line}",
                "warning",
            )
        return (
            f"Verdict: BORDERLINE — Review numbers below or click 'Override & Stage (Borderline)'.\n"
            f"Why: {reason}.\n{numbers_line}",
            "warning",
        )

    reason = report.failure_reason or msg or "Did not meet quality thresholds"
    return (
        f"Verdict: FAIL — Sample rejected.\n"
        f"Why: {reason}\n{numbers_line}",
        "error",
    )


class VoiceProfileEnrollmentDialog(tk.Toplevel):
    """
    Dialog for enrolling a speaker into the secure Vault v2 voice library.
    Strictly requires the vault to be unlocked.
    """

    def __init__(
        self,
        parent,
        enrollment_mgr: EnrollmentManager,
        notify_fn: Optional[Callable[[str, str], None]] = None,
        confirm_fn: Optional[Callable[[str, str], bool]] = None,
    ):
        super().__init__(parent)
        self.mgr = enrollment_mgr
        self.session: Optional[EnrollmentSession] = None
        self.success = False
        self.notify_fn = notify_fn
        self.confirm_fn = confirm_fn
        self._inspect_queue: queue.Queue = queue.Queue()
        self._inspect_cancel_event = threading.Event()
        self._inspect_thread_running = False
        self._inspect_poll_id: Optional[str] = None
        self._inspect_args_pending: Optional[dict] = None

        # Immediate Security Guard: Only accessible while unlocked
        if not self.mgr.vault.is_unlocked():
            if self.notify_fn:
                self.notify_fn(
                    "Voice Vault Locked",
                    "Voice Vault is locked. Voice profile enrollment is only accessible while the vault is unlocked with your passphrase.",
                )
            self.destroy()
            return

        self.title("Voice Profile Enrollment — Vault v2")
        theme.style_toplevel(self)
        self.resizable(True, True)
        self.transient(parent)
        theme.enable_window_buttons(self, maximize=True, minimize=False)
        self.grab_set()

        self._pending_sample = None
        self._pending_borderline_report: Optional[QualityCheckResult] = None
        self._pending_borderline_path: Optional[str] = None
        self._pending_borderline_range: Optional[tuple[float, float]] = None
        self._quality_kind: str = "info"

        self._build_ui()
        self.center_window()
        self.refresh_theme()
        theme.register_theme_dialog(self, self.refresh_theme)
        self.bind("<Configure>", self._on_configure)
        self.bind("<Escape>", lambda _e: self._on_escape())
        self.protocol("WM_DELETE_WINDOW", self.destroy)

    def destroy(self) -> None:
        ev = getattr(self, "_inspect_cancel_event", None)
        if ev is not None:
            ev.set()
        poll_id = getattr(self, "_inspect_poll_id", None)
        if poll_id is not None:
            try:
                self.after_cancel(poll_id)
            except Exception:
                pass
            self._inspect_poll_id = None
        super().destroy()

    def _on_escape(self) -> None:
        if self._inspect_thread_running:
            self._on_cancel_inspect()
        else:
            self.destroy()

    def center_window(self) -> None:
        theme.center_dialog(self, self.master, width=820, height=780, min_width=760, min_height=640)

    def _on_configure(self, event) -> None:
        if event.widget == self:
            self._update_wraplengths(event.width)

    def _update_wraplengths(self, dialog_width: int) -> None:
        outer_avail = max(320, dialog_width - 52)
        card_avail = max(280, dialog_width - 90)
        consent_avail = max(260, dialog_width - 120)
        for lbl, wrap in [
            (getattr(self, "_lbl_title", None), outer_avail),
            (getattr(self, "dup_banner", None), outer_avail),
            (getattr(self, "lbl_consent", None), consent_avail),
            (getattr(self, "lbl_range_hint", None), card_avail),
            (getattr(self, "inspect_stage_lbl", None), card_avail),
            (getattr(self, "quality_lbl", None), card_avail),
            (getattr(self, "progress_lbl", None), card_avail),
        ]:
            if lbl is not None:
                try:
                    if lbl.winfo_exists():
                        lbl.configure(wraplength=wrap)
                except Exception:
                    pass

    def refresh_theme(self) -> None:
        theme.style_toplevel(self)
        theme.enable_window_buttons(self, maximize=True, minimize=False)
        color_map = {
            "success": theme.COLOR_SUCCESS_FG,
            "warning": theme.COLOR_WARNING_FG,
            "error": theme.COLOR_ERROR_FG,
            "info": theme.COLOR_TEXT_SECONDARY,
        }
        try:
            if hasattr(self, "dup_banner") and self.dup_banner.winfo_exists():
                self.dup_banner.configure(foreground=theme.COLOR_WARNING_FG)
            if hasattr(self, "lbl_range_hint") and self.lbl_range_hint.winfo_exists():
                self.lbl_range_hint.configure(foreground=theme.COLOR_TEXT_SECONDARY)
            if hasattr(self, "inspect_stage_lbl") and self.inspect_stage_lbl.winfo_exists():
                self.inspect_stage_lbl.configure(foreground=theme.COLOR_TEXT_SECONDARY)
            if hasattr(self, "inspect_pct_lbl") and self.inspect_pct_lbl.winfo_exists():
                self.inspect_pct_lbl.configure(foreground=theme.COLOR_TEXT_SECONDARY)
            if hasattr(self, "quality_lbl") and self.quality_lbl.winfo_exists():
                self.quality_lbl.configure(foreground=color_map.get(self._quality_kind, theme.COLOR_TEXT_PRIMARY))
        except Exception:
            pass

    def _build_ui(self) -> None:
        self.container = ttk.Frame(self, padding=16)
        self.container.pack(fill="both", expand=True)

        # Footer packed first at bottom so it is never clipped
        footer = ttk.Frame(self.container)
        footer.pack(fill="x", side="bottom", pady=(6, 0))

        self.btn_cancel = ttk.Button(footer, text="Close", command=self.destroy)
        self.btn_cancel.pack(side="right", padx=(8, 0))

        self.btn_commit = ttk.Button(
            footer,
            text="Commit & Enrol in Vault",
            command=self._on_commit,
            style="Accent.TButton",
            state="disabled",
        )
        self.btn_commit.pack(side="right")

        self._lbl_title = ttk.Label(
            self.container,
            text="Voice Profile Enrollment (Vault v2)\nImport 3 to 5 reference samples (2 to 3 minutes total speech recommended). All biometric data is encrypted in Zone 2.",
            font="SS_BodyBold",
            wraplength=760,
            justify="left",
        )
        self._lbl_title.pack(fill="x", pady=(0, 6))

        # Permanently reserved slot for duplicate warning banner (zero layout jump)
        self.dup_slot = ttk.Frame(self.container, height=24)
        self.dup_slot.pack_propagate(False)
        self.dup_slot.pack(fill="x", pady=(0, 4))
        self.dup_banner = ttk.Label(
            self.dup_slot,
            text="",
            foreground=theme.COLOR_WARNING_FG,
            font="SS_Caption",
            wraplength=760,
            justify="left",
        )
        # Hidden when empty

        # --- Section 1: Person Identity & Consent ---
        id_card = ttk.LabelFrame(self.container, text="1. Speaker Identity & Auditable Consent", padding=10)
        id_card.pack(fill="x", pady=(0, 8))
        self.id_card = id_card

        row1 = ttk.Frame(id_card)
        row1.pack(fill="x", pady=(0, 6))
        ttk.Label(row1, text="Full Name:", width=12).pack(side="left")
        self.name_var = tk.StringVar()
        self.entry_name = ttk.Entry(row1, textvariable=self.name_var, width=32)
        self.entry_name.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.entry_name.focus_set()

        # Consent checkbox with wrapping label (never truncates at 100%-175%)
        consent_row = ttk.Frame(id_card)
        consent_row.pack(fill="x", pady=(2, 0))
        self.consent_var = tk.BooleanVar(value=False)
        self.chk_consent = ttk.Checkbutton(
            consent_row,
            text="",
            variable=self.consent_var,
            command=self._update_progress_and_commit_state,
        )
        self.chk_consent.pack(side="left", anchor="n", padx=(0, 4))
        self.lbl_consent = ttk.Label(
            consent_row,
            text="I confirm that explicit consent has been noted for this speaker to store voice biometrics locally.",
            wraplength=680,
            justify="left",
            cursor="hand2",
        )
        self.lbl_consent.pack(side="left", fill="x", expand=True)
        self.lbl_consent.bind("<Button-1>", lambda _e: self.chk_consent.invoke())

        # --- Section 2: Sample Import & Quality Inspection ---
        import_card = ttk.LabelFrame(self.container, text="2. Import Sample Audio / Video", padding=10)
        import_card.pack(fill="x", pady=(0, 8))

        row_file = ttk.Frame(import_card)
        row_file.pack(fill="x", pady=(0, 4))
        ttk.Label(row_file, text="Media File:", width=12).pack(side="left")
        self.file_var = tk.StringVar()
        self.entry_file = ttk.Entry(row_file, textvariable=self.file_var)
        self.entry_file.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.btn_browse = ttk.Button(row_file, text="Browse...", command=self._on_browse_file)
        self.btn_browse.pack(side="left")

        # Time Range + dedicated wrapping hint row (zero clipping at high scale)
        row_time = ttk.Frame(import_card)
        row_time.pack(fill="x", pady=(0, 2))
        ttk.Label(row_time, text="Range (s):", width=12).pack(side="left")
        ttk.Label(row_time, text="Start:").pack(side="left", padx=(0, 4))
        self.start_var = tk.StringVar(value="")
        ttk.Entry(row_time, textvariable=self.start_var, width=8).pack(side="left", padx=(0, 10))
        ttk.Label(row_time, text="End:").pack(side="left", padx=(0, 4))
        self.end_var = tk.StringVar(value="")
        ttk.Entry(row_time, textvariable=self.end_var, width=8).pack(side="left", padx=(0, 10))

        self.lbl_range_hint = ttk.Label(
            import_card,
            text="Optional: leave blank for entire media",
            font="SS_Caption",
            foreground=theme.COLOR_TEXT_SECONDARY,
            wraplength=680,
            justify="left",
        )
        self.lbl_range_hint.pack(fill="x", pady=(0, 6))

        # Action rows (split into 2 rows so full button labels fit at 100%-175% scale)
        row_act1 = ttk.Frame(import_card)
        row_act1.pack(fill="x", pady=(2, 4))
        self.btn_inspect = ttk.Button(row_act1, text="Inspect Sample", command=self._on_inspect_sample)
        self.btn_inspect.pack(side="left", padx=(0, 8))

        self.btn_stage_sample = ttk.Button(
            row_act1,
            text="Approve & Stage Sample",
            command=self._on_approve_and_stage,
            state="disabled",
        )
        self.btn_stage_sample.pack(side="left", padx=(0, 8))

        row_act2 = ttk.Frame(import_card)
        row_act2.pack(fill="x", pady=(0, 6))
        self.btn_accept_borderline = ttk.Button(
            row_act2,
            text="Override & Stage (Borderline)",
            command=self._on_override_borderline,
            state="disabled",
        )
        self.btn_accept_borderline.pack(side="left")

        # Permanently reserved stage progress bar row (zero layout jump)
        self.inspect_progress_frame = ttk.Frame(import_card)
        self.inspect_progress_frame.pack(fill="x", pady=(2, 4))

        self.inspect_stage_var = tk.StringVar(value="Idle — select a media file and click Inspect Sample.")
        self.inspect_stage_lbl = ttk.Label(
            self.inspect_progress_frame,
            textvariable=self.inspect_stage_var,
            font="SS_Caption",
            foreground=theme.COLOR_TEXT_SECONDARY,
            wraplength=680,
            justify="left",
        )
        self.inspect_stage_lbl.pack(fill="x", pady=(0, 2))

        pbar_row = ttk.Frame(self.inspect_progress_frame)
        pbar_row.pack(fill="x")
        self.inspect_pbar = ttk.Progressbar(pbar_row, orient="horizontal", mode="determinate", maximum=100.0, value=0.0)
        self.inspect_pbar.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.inspect_pct_lbl = ttk.Label(pbar_row, text="0%", font="SS_Caption", width=5, anchor="e")
        self.inspect_pct_lbl.pack(side="left", padx=(0, 8))
        self.btn_cancel_inspect = ttk.Button(
            pbar_row,
            text="Cancel",
            command=self._on_cancel_inspect,
            state="disabled",
        )
        self.btn_cancel_inspect.pack(side="right")

        # Permanently reserved quality metrics container (prevents jumping when quality_lbl shows/hides)
        self.quality_slot = ttk.Frame(import_card, height=84)
        self.quality_slot.pack_propagate(False)
        self.quality_slot.pack(fill="x", pady=(4, 0))
        self.quality_lbl = ttk.Label(
            self.quality_slot,
            text="",
            wraplength=680,
            font="SS_Caption",
            justify="left",
        )
        # Not packed initially

        # --- Section 3: Staged Samples Table & Approval ---
        samples_card = ttk.LabelFrame(self.container, text="3. Sample Approval & Target Progress", padding=10)
        samples_card.pack(fill="both", expand=True, pady=(0, 6))

        self.progress_lbl = ttk.Label(
            samples_card,
            text="Target: 3-5 samples (minimum 10s speech each) | Approved: 0 / 5 | Total Speech: 0.0s",
            font="SS_BodyBold",
            wraplength=680,
            justify="left",
        )
        self.progress_lbl.pack(fill="x", anchor="w", pady=(0, 6))

        self.sample_list_frame = ttk.Frame(samples_card)
        self.sample_list_frame.pack(fill="both", expand=True)
        self.sample_rows: list[ttk.Frame] = []

    def _set_dup_banner(self, text: str) -> None:
        if not text:
            self.dup_banner.config(text="")
            if self.dup_banner.winfo_ismapped():
                self.dup_banner.pack_forget()
            return
        self.dup_banner.config(text=text, foreground=theme.COLOR_WARNING_FG)
        if not self.dup_banner.winfo_ismapped():
            self.dup_banner.pack(fill="x", anchor="w")

    def _set_quality(self, text: str, fg: Optional[str] = None, kind: Optional[str] = None) -> None:
        if not text:
            self.quality_lbl.config(text="")
            if self.quality_lbl.winfo_ismapped():
                self.quality_lbl.pack_forget()
            return
        if kind:
            self._quality_kind = kind
        elif fg:
            low = str(fg).lower()
            if "27ae60" in low or "15803d" in low or "86efac" in low:
                self._quality_kind = "success"
            elif "d35400" in low or "b45309" in low or "fde047" in low:
                self._quality_kind = "warning"
            elif "555" in low:
                self._quality_kind = "info"
            else:
                self._quality_kind = "error"
        color_map = {
            "success": theme.COLOR_SUCCESS_FG,
            "warning": theme.COLOR_WARNING_FG,
            "error": theme.COLOR_ERROR_FG,
            "info": theme.COLOR_TEXT_SECONDARY,
        }
        resolved_fg = fg or color_map.get(self._quality_kind, theme.COLOR_ERROR_FG)
        self.quality_lbl.config(text=text, foreground=resolved_fg)
        if not self.quality_lbl.winfo_ismapped():
            self.quality_lbl.pack(fill="x", anchor="nw")
        try:
            self.quality_slot.update_idletasks()
            req_h = max(84, self.quality_lbl.winfo_reqheight() + 4)
            self.quality_slot.configure(height=req_h)
        except Exception:
            pass

    def _set_inspect_busy(self, busy: bool) -> None:
        self._inspect_thread_running = busy
        state_act = "disabled" if busy else "normal"
        try:
            self.btn_inspect.configure(state=state_act)
            self.btn_browse.configure(state=state_act)
            self.btn_cancel_inspect.configure(state="normal" if busy else "disabled")
            if busy:
                self.btn_stage_sample.configure(state="disabled")
                self.btn_accept_borderline.configure(state="disabled")
                self.btn_commit.configure(state="disabled")
            else:
                self._update_progress_and_commit_state()
        except Exception:
            pass

    def _on_cancel_inspect(self) -> None:
        if self._inspect_thread_running:
            self._inspect_cancel_event.set()
            self.inspect_stage_var.set("Cancelling inspection...")
            self.btn_cancel_inspect.configure(state="disabled")

    def _on_browse_file(self) -> None:
        types = [
            ("Audio/Video Files", "*.wav;*.mp3;*.m4a;*.mp4;*.mov;*.mkv;*.flac;*.aac"),
            ("All Files", "*.*"),
        ]
        path = filedialog.askopenfilename(parent=self, title="Select Sample Media File", filetypes=types)
        if path:
            self.file_var.set(path)

    def _ensure_session(self) -> bool:
        if self.session is not None:
            return True
        name = self.name_var.get().strip()
        if not name:
            self._set_quality("Please enter the speaker's full name first.", kind="error")
            self.entry_name.focus_set()
            return False

        if not self.consent_var.get():
            self._set_quality("Please check the consent confirmation box first.", kind="error")
            return False

        try:
            self.session = self.mgr.start_session(
                full_name=name,
                roles=["Speaker"],
                consent_noted=True,
            )
            return True
        except Exception as e:
            self._set_quality(f"Failed to start enrollment session: {e}", kind="error")
            return False

    def _on_inspect_sample(self, override_borderline: bool = False, confirm_inconsistency: bool = False) -> None:
        if self._inspect_thread_running:
            return
        if not self._ensure_session():
            return

        media_path = self.file_var.get().strip()
        if not media_path or not os.path.isfile(media_path):
            self._set_quality("Please select a valid media file.", kind="error")
            return

        time_range = None
        s_txt = self.start_var.get().strip()
        e_txt = self.end_var.get().strip()
        if s_txt and e_txt:
            try:
                s_val = float(s_txt)
                e_val = float(e_txt)
                if e_val <= s_val or s_val < 0:
                    self._set_quality("End time must be greater than start time.", kind="error")
                    return
                time_range = (s_val, e_val)
            except ValueError:
                self._set_quality("Start and end times must be valid numbers.", kind="error")
                return

        self._inspect_cancel_event.clear()
        while not self._inspect_queue.empty():
            try:
                self._inspect_queue.get_nowait()
            except queue.Empty:
                break

        self._inspect_args_pending = {
            "media_path": media_path,
            "time_range": time_range,
            "override_borderline": override_borderline,
            "confirm_inconsistency": confirm_inconsistency,
        }
        self._set_inspect_busy(True)
        self._set_quality("", kind="info")
        self.inspect_stage_var.set("Extracting audio...")
        self.inspect_pbar.configure(mode="determinate", value=5.0)
        self.inspect_pct_lbl.configure(text="5%")

        session_ref = self.session
        q_ref = self._inspect_queue
        cancel_ev = self._inspect_cancel_event

        def _worker() -> None:
            def _progress(stage: str, pct: Optional[float]) -> None:
                q_ref.put(("progress", stage, pct))

            try:
                ok, msg, pending, report = self.mgr.inspect_sample(
                    session=session_ref,
                    source_media_path=media_path,
                    time_range=time_range,
                    override_borderline=override_borderline,
                    confirm_inconsistency=confirm_inconsistency,
                    progress_callback=_progress,
                    cancel_event=cancel_ev,
                )
                q_ref.put(("result", ok, msg, pending, report, cancel_ev.is_set()))
            except Exception as exc:
                q_ref.put(("error", str(exc)))

        threading.Thread(target=_worker, daemon=True).start()
        self._inspect_poll_id = self.after(40, self._poll_inspect_queue)

    def _poll_inspect_queue(self) -> None:
        self._inspect_poll_id = None
        if not self.winfo_exists():
            return

        finished_item = None
        while True:
            try:
                item = self._inspect_queue.get_nowait()
            except queue.Empty:
                break
            kind = item[0]
            if kind == "progress":
                _, stage, pct = item
                if pct is None:
                    self.inspect_pbar.configure(mode="indeterminate")
                    self.inspect_stage_var.set(f"{stage}...")
                    self.inspect_pct_lbl.configure(text="...")
                else:
                    self.inspect_pbar.configure(mode="determinate", value=max(0.0, min(100.0, float(pct))))
                    suffix = "" if stage == "Done" else "..."
                    self.inspect_stage_var.set(f"{stage}{suffix}")
                    self.inspect_pct_lbl.configure(text=f"{int(round(pct))}%")
            else:
                finished_item = item
                break

        if finished_item is not None:
            self._handle_inspect_finished(finished_item)
            return

        if self._inspect_thread_running:
            self._inspect_poll_id = self.after(40, self._poll_inspect_queue)

    def _handle_inspect_finished(self, item: tuple) -> None:
        self._set_inspect_busy(False)
        kind = item[0]
        if kind == "error":
            self.inspect_stage_var.set("Inspection failed.")
            self.inspect_pbar.configure(mode="determinate", value=0.0)
            self.inspect_pct_lbl.configure(text="0%")
            self._set_quality(f"Result: FAIL — {item[1]}", kind="error")
            return

        _, ok, msg, pending, report, was_cancelled = item
        if was_cancelled:
            self._pending_sample = None
            self.inspect_stage_var.set("Inspection cancelled.")
            self.inspect_pbar.configure(mode="determinate", value=0.0)
            self.inspect_pct_lbl.configure(text="0%")
            self._set_quality("Inspection cancelled by user.", kind="warning")
            return

        self.inspect_stage_var.set("Done")
        self.inspect_pbar.configure(mode="determinate", value=100.0)
        self.inspect_pct_lbl.configure(text="100%")

        if self.session and self.session.duplicate_warning:
            self._set_dup_banner(f"Duplicate Warning: {self.session.duplicate_warning}")
        else:
            self._set_dup_banner("")

        formatted_text, report_kind = format_quality_metrics_report(ok, msg, report)

        if ok and pending and report:
            self._pending_sample = pending
            if report.verdict == "CLEAR_PASS":
                self.btn_stage_sample.config(state="normal")
                self.btn_accept_borderline.config(state="disabled")
                self._set_quality(formatted_text, kind="success")
            elif report.is_borderline:
                self.btn_stage_sample.config(state="disabled")
                self.btn_accept_borderline.config(state="normal")
                self._set_quality(formatted_text, kind="warning")
        else:
            self._pending_sample = None
            if report and report.is_borderline:
                self.btn_stage_sample.config(state="disabled")
                self.btn_accept_borderline.config(state="normal")
                self._set_quality(formatted_text, kind="warning")
            elif "inconsistency" in msg.lower() and self._inspect_args_pending:
                args = dict(self._inspect_args_pending)
                confirm = (
                    self.confirm_fn("Cross-Sample Inconsistency", f"{msg}\n\nAccept as same speaker?")
                    if self.confirm_fn
                    else messagebox.askyesno(
                        "Cross-Sample Inconsistency",
                        f"{msg}\n\nDo you want to accept this sample anyway as the same speaker?",
                        parent=self,
                    )
                )
                if confirm:
                    self._on_inspect_sample(
                        override_borderline=args["override_borderline"],
                        confirm_inconsistency=True,
                    )
                    return
                self._set_quality(formatted_text, kind="error")
            else:
                self._set_quality(formatted_text, kind=report_kind)

    def _on_approve_and_stage(self) -> None:
        """User explicitly clicked 'Approve & Stage Sample' for an inspected sample."""
        if not self._pending_sample or not self.session:
            return
        ok, msg = self.mgr.stage_sample(self.session, self._pending_sample, user_approved=True)
        self._pending_sample = None
        self.btn_stage_sample.config(state="disabled")
        self.btn_accept_borderline.config(state="disabled")
        if ok:
            self._set_quality(msg, kind="success")
            self._render_sample_list()
        else:
            self._set_quality(msg, kind="error")

    def _on_override_borderline(self) -> None:
        """User explicitly clicked 'Override & Stage (Borderline)'."""
        if not self.session:
            return
        if self._pending_sample is None:
            # Inspect produced borderline before creating PendingSample: re-run with override=True
            self._on_inspect_sample(override_borderline=True)
            return
        self._pending_sample.is_borderline_accepted = True
        ok, msg = self.mgr.stage_sample(self.session, self._pending_sample, user_approved=True)
        self._pending_sample = None
        self.btn_stage_sample.config(state="disabled")
        self.btn_accept_borderline.config(state="disabled")
        if ok:
            self._set_quality(f"{msg} (Borderline override recorded in audit trail)", kind="warning")
            self._render_sample_list()
        else:
            self._set_quality(msg, kind="error")

    def _render_sample_list(self) -> None:
        """Renders the staged samples in place without recreating parent containers."""
        for row in self.sample_rows:
            row.destroy()
        self.sample_rows.clear()

        if not self.session or not self.session.samples:
            self._update_progress_and_commit_state()
            return

        for sample in self.session.samples:
            row = ttk.Frame(self.sample_list_frame)
            row.pack(fill="x", pady=2)
            self.sample_rows.append(row)

            appr_var = tk.BooleanVar(value=sample.approved_by_user)

            def make_cmd(s_idx=sample.sample_index, v=appr_var):
                return lambda: self._on_toggle_sample_approval(s_idx, v.get())

            chk = ttk.Checkbutton(row, text=sample.sample_name, variable=appr_var, command=make_cmd())
            chk.pack(side="left", padx=(0, 8))

            q = sample.quality_report
            extra = " [Borderline Accepted]" if sample.is_borderline_accepted else ""
            incons = " [Inconsistent]" if sample.is_inconsistent else ""
            sec_s = compute_secondary_speaker_seconds(q)
            info = (
                f"{q.speech_duration_sec:.1f}s speech | SNR {q.snr_db:.1f} dB | "
                f"Overlap {q.overlap_duration_sec:.1f}s | Sec spk {sec_s:.1f}s{extra}{incons}"
            )
            badge_color = theme.COLOR_WARNING_FG if (sample.is_borderline_accepted or sample.is_inconsistent) else theme.COLOR_TEXT_SECONDARY
            lbl_info = ttk.Label(row, text=info, foreground=badge_color, font="SS_Caption")
            lbl_info.pack(side="left", fill="x", expand=True)

            def make_del(s_idx=sample.sample_index):
                return lambda: self._on_delete_sample(s_idx)

            btn_del = ttk.Button(row, text="✕", width=3, command=make_del())
            btn_del.pack(side="right")

        self._update_progress_and_commit_state()

    def _on_toggle_sample_approval(self, sample_idx: int, approved: bool) -> None:
        if self.session:
            self.mgr.set_sample_approval(self.session, sample_idx, approved)
            self._update_progress_and_commit_state()

    def _on_delete_sample(self, sample_idx: int) -> None:
        if self.session:
            self.mgr.remove_sample(self.session, sample_idx)
            self._render_sample_list()

    def _update_progress_and_commit_state(self) -> None:
        if not self.session:
            self.progress_lbl.config(text="Target: 3-5 samples (minimum 10s speech each) | Approved: 0 / 5 | Total Speech: 0.0s")
            self.btn_commit.config(state="disabled")
            return

        approved_count = self.session.approved_sample_count
        total_speech = self.session.total_speech_duration
        has_consent = self.consent_var.get()

        status_text = (
            f"Target: {MIN_ENROLLMENT_SAMPLES}-{MAX_ENROLLMENT_SAMPLES} samples | "
            f"Approved: {approved_count} / {MAX_ENROLLMENT_SAMPLES} | "
            f"Total Speech: {total_speech:.1f}s"
        )
        self.progress_lbl.config(text=status_text)

        can_commit = (approved_count >= MIN_ENROLLMENT_SAMPLES) and has_consent and not self._inspect_thread_running
        self.btn_commit.config(state="normal" if can_commit else "disabled")

    def _on_commit(self) -> None:
        if not self.session or self._inspect_thread_running:
            return

        self.inspect_stage_var.set("Encrypting reference WAVs and committing profile to Vault v2...")
        self.inspect_pbar.configure(mode="indeterminate")
        self.inspect_pct_lbl.configure(text="...")
        self._set_inspect_busy(True)
        q_commit: queue.Queue = queue.Queue()

        def _commit_worker():
            try:
                ok, msg = self.mgr.commit_enrollment(self.session)
                q_commit.put(("done", ok, msg))
            except Exception as exc:
                q_commit.put(("error", str(exc)))

        def _poll_commit():
            if not self.winfo_exists():
                return
            try:
                res = q_commit.get_nowait()
            except queue.Empty:
                self.after(40, _poll_commit)
                return
            self._set_inspect_busy(False)
            self.inspect_pbar.configure(mode="determinate", value=100.0 if res[0] == "done" and res[1] else 0.0)
            self.inspect_pct_lbl.configure(text="100%" if res[0] == "done" and res[1] else "0%")
            if res[0] == "error":
                self.inspect_stage_var.set("Commit failed.")
                self._set_quality(f"Commit Error: {res[1]}", kind="error")
                return
            _, ok, msg = res
            if ok:
                self.inspect_stage_var.set("Done")
                if self.notify_fn:
                    self.notify_fn("Enrollment Complete", msg)
                else:
                    messagebox.showinfo("Enrollment Complete", msg, parent=self)
                self.success = True
                self.destroy()
            else:
                self.inspect_stage_var.set("Commit failed.")
                self._set_quality(f"Commit Error: {msg}", kind="error")

        threading.Thread(target=_commit_worker, daemon=True).start()
        self.after(40, _poll_commit)
