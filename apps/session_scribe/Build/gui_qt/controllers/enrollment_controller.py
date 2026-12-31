"""
gui_qt/controllers/enrollment_controller.py

Pure-Python controller for Voice Profile Enrollment (ZERO PySide6 imports).
Calls scribe_core EnrollmentManager and sample_selector APIs with injectable
providers so tests run fast on synthetic data.

Phase Q4.1 additions:
- B1: Automatic best-sample selection proposals (optional search window, optional
      light scoring filter, swap candidate, explicit user approval required).
- B2: Add samples to an existing person (vault unlocked, NO TOTP / quarantine,
      soft limit 10, hard max 25, different-speaker < 0.65 & duplicate >= 0.82 warnings).

Security invariants:
- Vault must be unlocked to inspect/commit.
- Names and embeddings are NEVER logged and never leave the process.
- Override of BORDERLINE samples is recorded in the Keyed-MAC audit log via EnrollmentManager.
- Embedding VRAM is explicitly released on cancel/close.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from scribe_core.enrollment_manager import (
    HARD_MAX_SAMPLES_PER_PERSON,
    MAX_ENROLLMENT_SAMPLES,
    MIN_ENROLLMENT_SAMPLES,
    SOFT_MAX_SAMPLES_PER_PERSON,
    EnrollmentManager,
    EnrollmentSession,
    PendingSample,
)
from scribe_core.sample_selector import (
    DEFAULT_NUM_SAMPLES,
    MAX_PROPOSED_SAMPLES,
    SampleCandidate,
    SelectionResult,
    select_best_samples,
)
from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_quality_checker import QualityCheckResult
from scribe_core.voice_vault import VoiceVault


def compute_secondary_speaker_seconds(report: QualityCheckResult) -> float:
    bd = getattr(report, "speaker_breakdown", None) or {}
    if not bd:
        return 0.0
    durations = sorted((float(v) for v in bd.values()), reverse=True)
    return sum(durations[1:]) if len(durations) > 1 else 0.0


def format_quality_report(ok: bool, msg: str, report: Optional[QualityCheckResult]) -> Tuple[str, str]:
    """Plain-word quality metrics report returning (text, semantic_kind)."""
    if report is None:
        return (f"Result: FAIL — {msg}", "error")
    speech_s = float(report.speech_duration_sec)
    snr_db = float(report.snr_db)
    overlap_s = float(report.overlap_duration_sec)
    sec_s = compute_secondary_speaker_seconds(report)
    nums = (
        f"Speech: {speech_s:.1f} s  |  SNR: {snr_db:.1f} dB  |  "
        f"Overlap: {overlap_s:.1f} s  |  Secondary speaker: {sec_s:.1f} s"
    )
    if ok and report.verdict == "CLEAR_PASS":
        return (f"Verdict: PASS (CLEAR_PASS) — 1 speaker, meets thresholds.\n{nums}", "success")
    if report.is_borderline:
        reasons = report.failure_reason or "; ".join(report.borderline_reasons) or "Borderline threshold"
        if ok:
            return (f"Verdict: BORDERLINE (Overridden & Staged) — {reasons}.\n{nums}", "warning")
        return (f"Verdict: BORDERLINE — Click 'Override & Stage' to accept.\nWhy: {reasons}.\n{nums}", "warning")
    reason = report.failure_reason or msg or "Quality check failed"
    return (f"Verdict: CLEAR_FAIL — Sample rejected.\nWhy: {reason}\n{nums}", "error")


def format_time_mmss(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    m, sec = divmod(s, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{sec:02d}"
    return f"{m:02d}:{sec:02d}"


class EnrollmentController:
    """Pure-Python orchestration for Qt VoiceProfileEnrollmentDialog."""

    MIN_SAMPLES = MIN_ENROLLMENT_SAMPLES
    MAX_SAMPLES = MAX_ENROLLMENT_SAMPLES
    SOFT_MAX_SAMPLES = SOFT_MAX_SAMPLES_PER_PERSON
    HARD_MAX_SAMPLES = HARD_MAX_SAMPLES_PER_PERSON
    DEFAULT_PROPOSALS = DEFAULT_NUM_SAMPLES
    MAX_PROPOSALS = MAX_PROPOSED_SAMPLES

    def __init__(
        self,
        vault: VoiceVault,
        enrollment_mgr: Optional[EnrollmentManager] = None,
        inspect_fn: Optional[Callable[..., Tuple[bool, str, Optional[QualityCheckResult], Optional[PendingSample]]]] = None,
        select_fn: Optional[Callable[..., SelectionResult]] = None,
    ) -> None:
        self.vault = vault
        self.storage = VaultV2StorageEngine(vault)
        self.mgr = enrollment_mgr or EnrollmentManager(self.storage)
        self._custom_inspect_fn = inspect_fn
        self._custom_select_fn = select_fn

    def is_vault_unlocked(self) -> bool:
        return self.vault.is_unlocked()

    def get_existing_sample_count(self, spk_id: str) -> int:
        if not self.vault.is_unlocked():
            return 0
        try:
            meta, _ = self.storage.read_biometric_record(spk_id)
            return len(meta.get("sample_names", []))
        except Exception:
            return 0

    def can_commit(self, session: Optional[EnrollmentSession]) -> bool:
        if session is None or not self.vault.is_unlocked():
            return False
        if session.existing_spk_id:
            existing_n = self.get_existing_sample_count(session.existing_spk_id)
            return (
                session.approved_sample_count >= 1
                and (existing_n + session.approved_sample_count) <= self.HARD_MAX_SAMPLES
            )
        return (
            bool(session.consent_noted)
            and session.approved_sample_count >= self.MIN_SAMPLES
            and session.approved_sample_count <= self.MAX_SAMPLES
        )

    def start_session(self, full_name: str, roles: List[str], consent_noted: bool, notes: str = "") -> EnrollmentSession:
        return self.mgr.start_session(full_name=full_name, roles=roles, consent_noted=consent_noted, notes=notes or None)

    def start_add_samples_session(self, spk_id: str, event_name: str = "", notes: str = "") -> EnrollmentSession:
        return self.mgr.start_add_samples_session(spk_id=spk_id, event_name=event_name, notes=notes)

    def worker_propose_samples(
        self,
        emit_progress: Callable[[int, str], None],
        token: Any,
        media_path: str,
        search_window: Optional[Tuple[float, float]] = None,
        num_samples: int = DEFAULT_NUM_SAMPLES,
        apply_light_filter: bool = False,
        compare_filter_effect: bool = True,
    ) -> SelectionResult:
        """Run automatic best-sample selection in memory off the UI thread."""
        def _prog(stage: str, pct: float) -> None:
            if not token.is_cancelled:
                emit_progress(int(max(0, min(100, pct))), stage)

        try:
            if self._custom_select_fn is not None:
                return self._custom_select_fn(
                    media_path,
                    search_window=search_window,
                    num_samples=num_samples,
                    apply_light_filter=apply_light_filter,
                    compare_filter_effect=compare_filter_effect,
                    progress_callback=_prog,
                    cancel_event=token._event,
                )
            embed_fn = getattr(self.mgr.embedding_engine, "compute_embedding", None)
            return select_best_samples(
                source_media_path=media_path,
                search_window=search_window,
                num_samples=num_samples,
                apply_light_filter=apply_light_filter,
                compare_filter_effect=compare_filter_effect,
                embed_fn=embed_fn,
                progress_callback=_prog,
                cancel_event=token._event,
            )
        finally:
            self.release_gpu()

    def approve_candidate(
        self,
        session: EnrollmentSession,
        candidate: SampleCandidate,
        event_name: str = "",
        note: str = "",
    ) -> Dict[str, Any]:
        """
        Convert an explicitly user-approved SampleCandidate into a staged PendingSample.
        In add-to-existing mode, runs safety comparison against existing samples:
        - cosine < 0.65 -> different_speaker_warning
        - cosine >= 0.82 -> duplicate_warning
        """
        if not session.existing_spk_id and len(session.samples) >= self.MAX_SAMPLES:
            return {"ok": False, "message": f"Initial enrollment allows at most {self.MAX_SAMPLES} samples."}
        if session.existing_spk_id:
            existing_n = self.get_existing_sample_count(session.existing_spk_id)
            if (existing_n + len(session.samples) + 1) > self.HARD_MAX_SAMPLES:
                return {"ok": False, "message": f"Hard maximum of {self.HARD_MAX_SAMPLES} samples reached."}

        emb = candidate.embedding
        if emb is None:
            emb = np.zeros(256, dtype=np.float32)

        diff_warning: Optional[str] = None
        dup_warning: Optional[str] = None
        is_inconsistent = False
        sim_val = 1.0

        if session.existing_spk_id and self.vault.is_unlocked():
            try:
                cmp_res = self.mgr.evaluate_sample_against_profile(session.existing_spk_id, emb)
                sim_val = float(cmp_res["centroid_similarity"])
                if cmp_res["is_different_speaker"]:
                    is_inconsistent = True
                    diff_warning = (
                        f"WARNING: Looks like a DIFFERENT speaker "
                        f"(cosine {cmp_res['centroid_similarity']:.2f} < 0.65). "
                        f"Confirm only if certain before committing."
                    )
                if cmp_res["is_duplicate"]:
                    dup_warning = (
                        f"Duplicate warning: {cmp_res['max_sample_similarity'] * 100:.1f}% similar "
                        f"to an existing sample in this profile."
                    )
                    session.duplicate_warning = dup_warning
            except Exception:
                pass

        idx = len(session.samples) + 1
        pending = PendingSample(
            sample_index=idx,
            sample_name=f"sample_{idx}",
            source_path=candidate.source_path,
            time_range=(candidate.start_sec, candidate.end_sec),
            wav_bytes=candidate.wav_bytes,
            audio_data=candidate.audio_data,
            quality_report=candidate.to_quality_report(),
            embedding=np.asarray(emb, dtype=np.float32),
            approved_by_user=True,
            is_borderline_accepted=(candidate.verdict == "BORDERLINE"),
            is_inconsistent=is_inconsistent,
            consistency_similarity=sim_val,
            event_name=event_name or session.event_name or "",
            note=note or "",
            date_added_utc=datetime.now(timezone.utc).isoformat(),
        )
        candidate.approved_by_user = True
        candidate.rejected_by_user = False
        session.samples.append(pending)

        soft_warn: Optional[str] = None
        if session.existing_spk_id:
            total = self.get_existing_sample_count(session.existing_spk_id) + len(session.samples)
            if total > self.SOFT_MAX_SAMPLES:
                soft_warn = (
                    f"Soft limit reached: profile will have {total} samples "
                    f"(soft limit {self.SOFT_MAX_SAMPLES}, hard max {self.HARD_MAX_SAMPLES})."
                )
                session.soft_limit_warning = soft_warn

        return {
            "ok": True,
            "message": f"Approved proposal #{candidate.rank} ({format_time_mmss(candidate.start_sec)}–{format_time_mmss(candidate.end_sec)}).",
            "different_speaker_warning": diff_warning,
            "duplicate_warning": dup_warning,
            "soft_limit_warning": soft_warn,
            "pending": pending,
        }

    def swap_candidate(self, selection: SelectionResult, proposal_index: int) -> Optional[SampleCandidate]:
        """Replace proposal at *proposal_index* with the next unused backup candidate."""
        if not (0 <= proposal_index < len(selection.selected)):
            return None
        if not selection.backup_candidates:
            return None
        old = selection.selected[proposal_index]
        old.rejected_by_user = True
        replacement = selection.backup_candidates.pop(0)
        replacement.rank = old.rank
        selection.selected[proposal_index] = replacement
        return replacement

    def worker_inspect_sample(
        self,
        emit_progress: Callable[[int, str], None],
        token: Any,
        session: EnrollmentSession,
        media_path: str,
        time_range: Optional[Tuple[float, float]] = None,
        override_borderline: bool = False,
    ) -> Dict[str, Any]:
        """Run in-memory FFmpeg extraction, VAD, diarization, overlap & embedding off UI thread."""
        def _prog(stage: str, pct: float) -> None:
            if not token.is_cancelled:
                emit_progress(int(max(0, min(100, pct))), stage)

        try:
            if self._custom_inspect_fn is not None:
                ok, msg, report, sample = self._custom_inspect_fn(
                    session, media_path, time_range, override_borderline, _prog, token
                )
            else:
                ok, msg, sample, report = self.mgr.inspect_sample(
                    session=session,
                    source_media_path=media_path,
                    time_range=time_range,
                    override_borderline=override_borderline,
                    progress_callback=_prog,
                    cancel_event=token._event,
                )
                if ok and sample is not None:
                    ok_st, msg_st = self.mgr.stage_sample(session=session, pending=sample, user_approved=True)
                    ok, msg = ok_st, msg_st
            text, kind = format_quality_report(ok, msg, report)
            return {
                "ok": ok,
                "message": msg,
                "report": report,
                "sample": sample,
                "report_text": text,
                "kind": kind,
                "duplicate_warning": session.duplicate_warning,
                "consistency_warnings": sum(1 for s in session.samples if s.is_inconsistent),
                "approved_count": session.approved_sample_count,
                "total_speech_sec": session.total_speech_duration,
            }
        finally:
            self.release_gpu()

    def worker_stage_override(
        self,
        emit_progress: Callable[[int, str], None],
        _token: Any,
        session: EnrollmentSession,
        media_path: str,
        time_range: Optional[Tuple[float, float]] = None,
    ) -> Tuple[bool, str]:
        emit_progress(50, "Staging borderline override (audit trail)...")
        ok, msg, sample, _rep = self.mgr.inspect_sample(
            session=session,
            source_media_path=media_path,
            time_range=time_range,
            override_borderline=True,
        )
        if ok and sample is not None:
            ok, msg = self.mgr.stage_sample(session=session, pending=sample, user_approved=True)
        emit_progress(100, "Staged." if ok else "Stage failed.")
        return ok, msg

    def worker_commit(
        self,
        emit_progress: Callable[[int, str], None],
        _token: Any,
        session: EnrollmentSession,
        event_name: str = "",
        note: str = "",
        confirm_different_speaker: bool = False,
    ) -> Tuple[bool, str]:
        if not self.vault.is_unlocked():
            return False, "Voice Vault is locked; unlock before committing."
        if session.existing_spk_id:
            emit_progress(40, "Adding approved samples to Vault v2 profile...")
            ok, msg, _info = self.mgr.add_samples_to_profile(
                spk_id=session.existing_spk_id,
                approved_samples=session.samples,
                event_name=event_name or session.event_name,
                note=note,
                confirm_different_speaker=confirm_different_speaker,
            )
            emit_progress(100, "Samples added." if ok else "Add failed.")
            return ok, msg
        if session.approved_sample_count < self.MIN_SAMPLES:
            return False, f"At least {self.MIN_SAMPLES} approved samples required."
        emit_progress(40, "Encrypting and committing profile to Vault v2...")
        ok, msg = self.mgr.commit_enrollment(session)
        emit_progress(100, "Committed." if ok else "Commit failed.")
        return ok, msg

    def release_gpu(self) -> None:
        """Explicitly release embedding model VRAM (safe no-op if not loaded)."""
        try:
            eng = getattr(self.mgr, "embedding_engine", None)
            if eng is not None and hasattr(eng, "release_vram"):
                eng.release_vram()
        except Exception:
            pass
