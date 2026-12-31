"""
gui_qt/controllers/stage3_controller.py

Pure-Python Stage 3 controller (zero Qt imports).
Encapsulates manifest/state loading, clip path resolution, 1-to-1 model/language
mapping (matching Tk Stage 3), vault gating, Approve/Combine (allowed while locked),
real cloud preflight/test, real TranscriptionManager subprocess execution with
masked per-run log files, atomic rollback on failed/cancelled Re-transcribe,
cancellation + GPU release, totals, and throttled telemetry snapshots.

Does NOT modify Tk gui/ behaviour.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
import re
import shutil
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

from scribe_core import cloud_engine
from scribe_core import model_registry
from scribe_core import session_tracker
from scribe_core.clip_state import (
    _load_raw as state_load_raw,
    _save_raw as state_save_raw,
    clear_multiple_clip_approvals,
    compute_transcript_hash,
    read_clip as state_read_clip,
    set_multiple_clip_approvals,
    validate_and_reconcile_approvals,
)
from scribe_core.combined_transcripts import (
    build_combined_transcripts,
    is_completed_transcript_file,
)
from scribe_core.event_paths import (
    derive_event_paths,
    get_manifest_event_id,
    resolve_clip_media_path,
    validate_clips_for_event,
)
from scribe_core.transcription_manager import TranscriptionManager
from scribe_core.voice_vault import VoiceVault, require_unlocked_vault


_PLACEHOLDER_SPEAKER_RE = re.compile(r"^speaker\s+\d+$", re.IGNORECASE)
_SECRET_KEY_RE = re.compile(r"(nvapi-[A-Za-z0-9_\-]{6,}|hf_[A-Za-z0-9_\-]{6,}|sk-[A-Za-z0-9_\-]{8,}|gsk_[A-Za-z0-9_\-]{8,})")

_BENIGN_WARNING_PATTERNS = (
    "userwarning:",
    "futurewarning:",
    "deprecationwarning:",
    "runtimewarning:",
    "flash attention",
    "triton kernels",
    "falling back to a slower",
    "median kernel implementation",
    "dtw implementation",
    "sdp_utils.cpp",
    "warnings.warn(",
    "scaled_dot_product_attention(",
    "pkg_resources is deprecated",
    "pyannote.audio",
)


def is_benign_warning(line: str) -> bool:
    """Return True for benign Python/PyTorch/Whisper fallback notices."""
    if not line:
        return False
    low = line.lower()
    if "traceback (most recent call last)" in low or "outofmemoryerror" in low or "cuda out of memory" in low:
        return False
    if any(p in low for p in _BENIGN_WARNING_PATTERNS):
        return True
    if "warning:" in low and "error" not in low and "failed:" not in low:
        return True
    return False


def classify_worker_error(
    raw_message: str,
    details_lines: Sequence[str] = (),
    exit_code: Optional[int] = None,
    extra_secrets: Sequence[str] = (),
) -> Tuple[str, str]:
    """
    Convert raw worker failure output into:
      (friendly_one_line_summary, masked_non_warning_details_text)

    Benign warnings (UserWarning, flash attention, Triton, DTW/median fallbacks)
    are ALWAYS stripped from both the summary and details.
    """
    filtered_details: List[str] = []
    for ln in [*(raw_message or "").splitlines(), *details_lines]:
        s = mask_secrets(str(ln).strip(), extra_secrets=extra_secrets)
        if not s or is_benign_warning(s):
            continue
        if s not in filtered_details:
            filtered_details.append(s)

    combined = "\n".join(filtered_details)
    low = f"{raw_message}\n{combined}".lower()

    if exit_code is None:
        m_code = re.search(r"exit code\s+(-?\d+)", low)
        if m_code:
            try:
                exit_code = int(m_code.group(1))
            except ValueError:
                pass

    if any(k in low for k in ("cuda out of memory", "outofmemoryerror", "cublas_status_alloc_failed", "out of memory", "not enough gpu memory")):
        friendly = "Not enough GPU memory for this model. Try Whisper medium or a cloud model."
    elif any(k in low for k in ("ffmpeg executable not found", "ffmpeg not found", "winerror 2")) and "ffmpeg" in low:
        friendly = "FFmpeg was not found. Install FFmpeg and ensure it is on PATH."
    elif any(k in low for k in ("model file", "failed to load whisper model", "no such file")) and any(k in low for k in ("whisper", ".pt", "download", "model")):
        friendly = "Whisper model file is missing or could not be loaded. Check your cache or internet connection."
    elif any(k in low for k in ("function_not_found", "not found for account")):
        friendly = cloud_engine.UNAVAILABLE_MODEL_MESSAGE
    elif any(k in low for k in ("401", "403", "unauthenticated", "invalid api key", "api key not found", "missing api key", "needs api key")):
        friendly = "Cloud authentication failed or API key is missing. Check Stage 1 → APIs."
    elif any(k in low for k in ("deadline_exceeded", "timed out", "timeout")):
        friendly = "The transcription request timed out. Try again or switch to a local model."
    elif (exit_code is not None and (exit_code < 0 or exit_code in (137, 139, 3221225477, 3221225480))) or any(
        k in low for k in ("killed", "segfault", "access violation", "0xc0000005", "0xc0000008")
    ):
        friendly = "The transcription worker crashed or was stopped unexpectedly. Open Details for diagnostics."
    elif "warnings only" in low or (not filtered_details and exit_code not in (None, 0)):
        code_txt = f"exit code {exit_code}" if exit_code is not None else "unexpected error"
        friendly = f"Transcription worker stopped ({code_txt}) without a clear error message. Open Details or check the run log."
    else:
        # Take the last meaningful non-warning line, capped cleanly
        last_line = filtered_details[-1] if filtered_details else mask_secrets(str(raw_message or "Transcription failed."), extra_secrets=extra_secrets)
        last_line = re.sub(r"^Transcription worker failed with exit code -?\d+:\s*", "", last_line).strip()
        if not last_line or is_benign_warning(last_line):
            friendly = "Transcription failed unexpectedly. Open Details for the log."
        else:
            friendly = last_line if len(last_line) <= 160 else (last_line[:157].rstrip() + "...")

    details_text = "\n".join(filtered_details[-25:])
    if not details_text and exit_code is not None:
        details_text = f"Worker exited with code {exit_code}. Check the per-run log file or enable 'Show warnings'."
    return friendly, details_text

LANGUAGE_OPTIONS: List[Tuple[str, str]] = [
    ("English (en)", "en"),
    ("Auto-detect", "auto"),
    ("Hindi (hi)", "hi"),
    ("Tamil (ta)", "ta"),
    ("Telugu (te)", "te"),
    ("Kannada (kn)", "kn"),
    ("Malayalam (ml)", "ml"),
]


def mask_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Mask API keys / HF tokens in log lines and error banners."""
    if not text:
        return ""
    out = _SECRET_KEY_RE.sub("***REDACTED***", str(text))
    for sec in extra_secrets:
        if sec and len(sec) >= 6:
            out = out.replace(sec, "***REDACTED***")
    return out


def resolve_model_job_spec(model_id: str) -> Dict[str, Any]:
    """
    Map a dropdown model_id to the exact (engine, local_model, cloud_profile_id,
    cloud_profile_dict) contract that transcribe_worker.py & Tk Stage 3 expect.
    """
    mid = (model_id or "whisper-medium").strip()
    info = model_registry.get_model(mid)
    if info is not None and info.provider == "nvidia":
        prof_id = "nvidia_whisper" if "whisper" in info.id.lower() else "nvidia_parakeet"
        prof = cloud_engine.get_profile_by_id(prof_id)
        return {
            "model_id": info.id,
            "display_name": info.name,
            "engine": "cloud",
            "local_model": "medium",  # Local fallback matches Tk Stage 3
            "cloud_profile_id": prof_id,
            "cloud_profile": prof.to_dict() if prof else None,
            "cloud_profile_obj": prof,
        }
    # Local Whisper expects bare size names: tiny | base | small | medium
    short = mid.replace("whisper-", "")
    if short not in ("tiny", "base", "small", "medium", "large-v3", "large-v3-turbo", "turbo"):
        short = "medium"
    return {
        "model_id": info.id if info else f"whisper-{short}",
        "display_name": info.name if info else f"Whisper {short.title()} (Local)",
        "engine": "local",
        "local_model": short,
        "cloud_profile_id": None,
        "cloud_profile": None,
        "cloud_profile_obj": None,
    }


def compute_glossary_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:8]


def format_status_display(status: str) -> str:
    """Symbol + text status display (never color alone)."""
    if not status:
        return "Pending"
    s = status.strip()
    if s.startswith("● "):
        return s
    if s == "Queued":
        return "Queued"
    if s in ("Done", "Completed"):
        return "✓ Done"
    if s == "Done (test)":
        return "✓ Done (test)"
    if s == "Edited":
        return "✓ Edited"
    if s in ("Running", "Transcribing…"):
        return "● Transcribing"
    if s in ("Diarizing", "Diarizing…"):
        return "● Diarizing"
    if s in ("Identifying", "Identifying…"):
        return "● Identifying"
    if s == "Failed":
        return "✕ Failed"
    if s == "File missing":
        return "✕ File missing"
    if s in ("Diff settings", "Different settings"):
        return "! Different settings"
    if s == "Pending (forced)":
        return "● Pending (forced)"
    if s.startswith("Resuming at"):
        return f"● {s}"
    return s


def format_approval_display(is_approved: bool) -> str:
    return "✓ Approved" if is_approved else "— Not approved"


def format_duration_hhmmss(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    try:
        total = max(0, int(round(float(seconds))))
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"
    except (ValueError, TypeError):
        return "—"


def format_failover_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    try:
        sec = float(seconds)
        if sec <= 0:
            return "—"
        total_tenths = int(round(sec * 10))
        tenths = total_tenths % 10
        total_seconds = total_tenths // 10
        h, rem = divmod(total_seconds, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}.{tenths}"
    except (ValueError, TypeError):
        return "—"


def compute_clip_disk_status(clip: Dict[str, Any], paths: Dict[str, str], current_ghash: str) -> str:
    """Pure-Python parity with gui.stage3_tab._clip_disk_status()."""
    resolved = resolve_clip_media_path(clip, paths.get("event_root", ""))
    if resolved:
        clip["path"] = resolved
        clip_path = resolved
    else:
        clip_path = clip.get("path", "")
        if clip_path:
            return "File missing"

    stem, _ = os.path.splitext(clip.get("name", ""))
    if not stem:
        return "Pending"

    state_path = paths.get("state", "")
    transcripts_txt = os.path.join(paths.get("transcripts", ""), f"{stem}.txt")
    test_txt = os.path.join(paths.get("test", ""), f"{stem}.txt")

    for txt_path, done_label in ((transcripts_txt, "Done"), (test_txt, "Done (test)")):
        if is_completed_transcript_file(txt_path):
            rec = state_read_clip(state_path, stem) if state_path else {}
            if rec and rec.get("edited"):
                return "Edited"
            if rec and rec.get("glossary_hash") and rec.get("glossary_hash") != current_ghash:
                return "Diff settings"
            return done_label

    if state_path and clip_path:
        st_rec = session_tracker.get_video_state(clip_path, state_path)
        if st_rec:
            st_status = st_rec.get("status", "")
            completed_up_to = float(st_rec.get("completed_up_to", 0.0))
            if st_status == "completed":
                return "Completed"
            if completed_up_to > 0.0 and st_status in ("in_progress", "pending", "failed"):
                return session_tracker.format_resume_status(completed_up_to, st_status)
            if st_status == "failed":
                return "Failed"
    return "Pending"


@dataclass
class ClipRow:
    index: int
    stem: str
    name: str
    path: str
    session_id: int
    speaker: str
    speaker_count: int = 1
    duration_sec: float = 0.0
    status: str = "Pending"
    progress_pct: float = 0.0
    stage_label: str = ""
    engine: str = "local"
    processing_time_sec: Optional[float] = None
    failover_time_sec: Optional[float] = None
    approved: bool = False
    forced: bool = False
    error_message: str = ""
    raw_clip: Dict[str, Any] = field(default_factory=dict)

    @property
    def duration_text(self) -> str:
        return format_duration_hhmmss(self.duration_sec)

    @property
    def status_display(self) -> str:
        if self.forced and self.status in ("Pending", "Done", "Done (test)", "Diff settings"):
            return "● Pending (forced)"
        return format_status_display(self.status)

    @property
    def time_taken_text(self) -> str:
        return format_duration_hhmmss(self.processing_time_sec) if self.processing_time_sec else "—"

    @property
    def failover_text(self) -> str:
        return format_failover_time(self.failover_time_sec)

    @property
    def approval_display(self) -> str:
        return format_approval_display(self.approved)


@dataclass
class Stage3Totals:
    clip_count: int = 0
    total_duration_sec: float = 0.0
    total_time_taken_sec: float = 0.0
    total_failover_sec: float = 0.0
    timed_count: int = 0
    done_count: int = 0
    failed_count: int = 0
    approved_count: int = 0


@dataclass
class TelemetrySnapshot:
    running: bool = False
    overall_pct: float = 0.0
    active_clip: str = ""
    active_stage: str = "Idle"
    clip_index: int = 0
    clip_total: int = 0
    elapsed_text: str = "00:00:00"
    eta_text: str = "—"
    gpu_util_pct: Optional[float] = None
    vram_used_mb: Optional[float] = None
    vram_total_mb: Optional[float] = None
    log_lines: List[str] = field(default_factory=list)
    warnings_lines: List[str] = field(default_factory=list)
    last_log_path: str = ""
    clip_updates: Dict[str, Dict[str, Any]] = field(default_factory=dict)


@dataclass
class LoadedEvent:
    event_root: str
    event_id: str
    manifest_data: Dict[str, Any]
    paths: Dict[str, str]
    clips: List[ClipRow]
    totals: Stage3Totals
    warnings: List[str] = field(default_factory=list)
    test_approved: bool = False


def compute_totals(rows: Sequence[ClipRow]) -> Stage3Totals:
    tot = Stage3Totals(clip_count=len(rows))
    for r in rows:
        tot.total_duration_sec += max(0.0, float(r.duration_sec or 0.0))
        if r.processing_time_sec is not None and r.processing_time_sec > 0:
            tot.total_time_taken_sec += float(r.processing_time_sec)
            tot.timed_count += 1
        if r.failover_time_sec is not None and r.failover_time_sec > 0:
            tot.total_failover_sec += float(r.failover_time_sec)
        if r.status in ("Done", "Done (test)", "Edited", "Completed"):
            tot.done_count += 1
        if r.status in ("Failed", "File missing"):
            tot.failed_count += 1
        if r.approved:
            tot.approved_count += 1
    return tot


def has_placeholder_names(manifest_data: Dict[str, Any]) -> List[str]:
    placeholders: List[str] = []
    for sess in manifest_data.get("sessions", []):
        spk = str(sess.get("speaker") or "").strip()
        if _PLACEHOLDER_SPEAKER_RE.match(spk):
            placeholders.append(spk)
    return sorted(set(placeholders))


def sample_gpu_vram() -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """Lightweight non-blocking GPU/VRAM probe (never initializes CUDA or loads a model)."""
    try:
        import sys as _sys

        torch_mod = _sys.modules.get("torch")
        if torch_mod is None or not torch_mod.cuda.is_available() or not torch_mod.cuda.is_initialized():
            return None, None, None
        free_b, total_b = torch_mod.cuda.mem_get_info()
        used_mb = round((total_b - free_b) / (1024.0 * 1024.0), 0)
        total_mb = round(total_b / (1024.0 * 1024.0), 0)
        return None, used_mb, total_mb
    except Exception:
        return None, None, None


class _ClipBackupGuard:
    """
    Protects existing transcript, cluster JSON, and clip_state entry during
    Re-transcribe. If the run fails or is cancelled, all backed-up artifacts
    are restored atomically so nothing is ever truncated or lost.
    """

    def __init__(self, paths: Dict[str, str], stems: Sequence[str]) -> None:
        self.paths = paths
        self.stems = list(stems)
        self._files: Dict[str, Optional[bytes]] = {}
        self._state_entries: Dict[str, Optional[dict]] = {}

    def capture(self) -> None:
        state_path = self.paths.get("state", "")
        raw_state = state_load_raw(state_path) if state_path else {"clips": {}}
        clips_map = raw_state.get("clips", {})
        clusters_dir = os.path.join(state_path, "clusters") if state_path else ""
        for stem in self.stems:
            self._state_entries[stem] = dict(clips_map[stem]) if stem in clips_map else None
            for p in (
                os.path.join(self.paths.get("transcripts", ""), f"{stem}.txt"),
                os.path.join(self.paths.get("test", ""), f"{stem}.txt"),
                os.path.join(clusters_dir, f"{stem}.json") if clusters_dir else "",
            ):
                if not p:
                    continue
                if os.path.isfile(p):
                    try:
                        with open(p, "rb") as fh:
                            self._files[p] = fh.read()
                    except OSError:
                        pass
                else:
                    self._files[p] = None

    def restore(self) -> None:
        for path, data in self._files.items():
            if data is None:
                continue
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = path + ".restore.tmp"
                with open(tmp, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, path)
            except OSError:
                pass
        state_path = self.paths.get("state", "")
        if state_path and self._state_entries:
            try:
                raw_state = state_load_raw(state_path)
                clips_map = raw_state.setdefault("clips", {})
                for stem, prev in self._state_entries.items():
                    if prev is None:
                        clips_map.pop(stem, None)
                    else:
                        clips_map[stem] = prev
                state_save_raw(state_path, raw_state)
            except Exception:
                pass


class Stage3Controller:
    """Pure-Python orchestration for Qt Stage 3 screen (zero Qt imports)."""

    def __init__(
        self,
        vault: VoiceVault,
        transcription_mgr: Optional[TranscriptionManager] = None,
        transcribe_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        cloud_test_fn: Optional[Callable[..., Tuple[bool, str]]] = None,
        gpu_release_fn: Optional[Callable[[], None]] = None,
    ) -> None:
        self.vault = vault
        self.transcription_mgr = transcription_mgr or TranscriptionManager(vault=vault)
        self._custom_transcribe_fn = transcribe_fn
        self._custom_cloud_test_fn = cloud_test_fn
        self._custom_gpu_release_fn = gpu_release_fn

        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._running = False
        self._overall_pct = 0.0
        self._active_clip = ""
        self._active_stage = "Idle"
        self._clip_index = 0
        self._clip_total = 0
        self._run_started_at = 0.0
        self._run_elapsed_sec = 0.0
        self._last_log_path = ""
        self._log_buf: Deque[str] = deque(maxlen=200)
        self._warnings_buf: Deque[str] = deque(maxlen=200)
        self._pending_clip_updates: Dict[str, Dict[str, Any]] = {}
        self._run_log_fp = None

    def get_model_options(self) -> List[Tuple[str, str]]:
        opts: List[Tuple[str, str]] = []
        seen_names = set()
        for mid, info in model_registry.MODELS_CATALOG.items():
            # Omit retired models (including legacy nvidia/parakeet-ctc-1.1b)
            if info.is_retired:
                continue
            if info.is_active and not info.is_disabled_template:
                label = info.name
                if label in seen_names:
                    label = f"{label} ({mid})"
                seen_names.add(label)
                opts.append((label, mid))
        return opts or [("Whisper Medium (Local, Default)", "whisper-medium")]

    def get_chunk_plan_info(self, model_id: str, duration_sec: float) -> str:
        if ":" in (model_id or ""):
            from scribe_core.stt_providers import get_provider_registry

            return get_provider_registry().format_chunk_info(model_id, duration_sec)
        return model_registry.format_chunk_plan_info(model_id, duration_sec)

    def check_models_availability(self, force: bool = False) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for m in model_registry.get_cloud_models(include_templates=False):
            out[m.id] = cloud_engine.check_model_availability(m.id, force=force)
        return out

    def get_language_options(self) -> List[Tuple[str, str]]:
        return list(LANGUAGE_OPTIONS)

    def check_vault_gate(self, action: str = "starting transcription") -> Tuple[bool, str, bool]:
        """Enforce unlocked Vault v2 at every transcription entry point."""
        try:
            require_unlocked_vault(self.vault, action=action)
            return True, "", False
        except Exception as exc:
            return False, str(exc), not self.vault.is_initialized()

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def _open_run_log(self, loaded: LoadedEvent) -> str:
        log_dir = os.path.join(loaded.paths["scribe"], "logs")
        os.makedirs(log_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(log_dir, f"qt_run_{stamp}.log")
        try:
            self._run_log_fp = open(path, "a", encoding="utf-8")
            with self._lock:
                self._last_log_path = path
        except OSError:
            self._run_log_fp = None
        return path

    def _close_run_log(self) -> None:
        fp = self._run_log_fp
        self._run_log_fp = None
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass

    def append_log(self, line: str, extra_secrets: Sequence[str] = (), is_warning: Optional[bool] = None) -> None:
        safe = mask_secrets(line, extra_secrets=extra_secrets)
        ts = datetime.now().strftime("%H:%M:%S")
        entry = f"[{ts}] {safe}"
        warn_flag = is_benign_warning(safe) if is_warning is None else bool(is_warning)
        with self._lock:
            if warn_flag:
                self._warnings_buf.append(entry)
            else:
                self._log_buf.append(entry)
        if self._run_log_fp is not None:
            try:
                tag = "[WARN] " if warn_flag else ""
                self._run_log_fp.write(f"{tag}{entry}\n")
                self._run_log_fp.flush()
            except Exception:
                pass

    def clear_logs(self) -> None:
        with self._lock:
            self._log_buf.clear()
            self._warnings_buf.clear()

    def get_telemetry(self) -> TelemetrySnapshot:
        gpu_util, vram_used, vram_total = sample_gpu_vram()
        with self._lock:
            pct = float(self._overall_pct)
            eta = "—"
            elapsed_sec = self._run_elapsed_sec
            if self._running and self._run_started_at > 0.0:
                elapsed_sec = max(0.0, time.monotonic() - self._run_started_at)
                if pct > 1.0:
                    rem = elapsed_sec * (100.0 - pct) / pct
                    eta = format_duration_hhmmss(rem)
            updates = dict(self._pending_clip_updates)
            self._pending_clip_updates.clear()
            return TelemetrySnapshot(
                running=self._running,
                overall_pct=round(pct, 1),
                active_clip=self._active_clip,
                active_stage=self._active_stage,
                clip_index=self._clip_index,
                clip_total=self._clip_total,
                elapsed_text=format_duration_hhmmss(elapsed_sec),
                eta_text=eta,
                gpu_util_pct=gpu_util,
                vram_used_mb=vram_used,
                vram_total_mb=vram_total,
                log_lines=list(self._log_buf),
                warnings_lines=list(self._warnings_buf),
                last_log_path=self._last_log_path,
                clip_updates=updates,
            )

    def load_event_clips(
        self,
        event_root: str,
        glossary_text: str = "",
        alias_to_name: Optional[Dict[str, str]] = None,
    ) -> LoadedEvent:
        """Load manifest.json, clip_state.json, resolve stale media paths, build ClipRows."""
        if not event_root or not os.path.isdir(event_root):
            raise FileNotFoundError(f"Event folder not found: {event_root}")
        paths = derive_event_paths(event_root)
        manifest_path = paths["manifest"]
        if not os.path.isfile(manifest_path):
            raise FileNotFoundError(f"No manifest.json found in {manifest_path}")

        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest_data = json.load(fh)

        ghash = compute_glossary_hash(glossary_text)
        state_path = paths["state"]
        warnings: List[str] = []
        rows: List[ClipRow] = []
        all_raw_clips: List[Dict[str, Any]] = []

        idx = 1
        for sess in manifest_data.get("sessions", []):
            sess_id = int(sess.get("session_id", 1) or 1)
            raw_spk = str(sess.get("speaker") or f"Session_{sess_id}").strip()
            disp_spk = (alias_to_name or {}).get(raw_spk, raw_spk)
            roster = sess.get("roster") or []
            panelists = sess.get("panelists") or []
            spk_count = max(1, len(roster) or (len(panelists) + (1 if sess.get("host") else 0)) or 1)

            for raw in sess.get("clips", []):
                clip_copy = dict(raw)
                status = compute_clip_disk_status(clip_copy, paths, ghash)
                all_raw_clips.append(clip_copy)
                cname = str(clip_copy.get("name", ""))
                stem, _ = os.path.splitext(cname)
                rec = state_read_clip(state_path, stem) if (state_path and stem) else {}
                dur = float(clip_copy.get("duration") or 0.0)
                pt = rec.get("processing_time_sec")
                ft = rec.get("failover_time_sec")
                if ft is None and isinstance(rec.get("failover_info"), dict):
                    ft = rec["failover_info"].get("failover_time_sec")
                approved = bool(rec.get("approved", False))
                pct = 100.0 if status in ("Done", "Done (test)", "Edited", "Completed") else 0.0

                rows.append(
                    ClipRow(
                        index=idx,
                        stem=stem,
                        name=cname,
                        path=str(clip_copy.get("path", "")),
                        session_id=sess_id,
                        speaker=disp_spk,
                        speaker_count=spk_count,
                        duration_sec=dur,
                        status=status,
                        progress_pct=pct,
                        stage_label=status,
                        engine=str(rec.get("engine") or "local"),
                        processing_time_sec=float(pt) if pt is not None else None,
                        failover_time_sec=float(ft) if ft is not None else None,
                        approved=approved,
                        raw_clip=clip_copy,
                    )
                )
                idx += 1

        if state_path and rows:
            try:
                validate_and_reconcile_approvals(
                    state_path,
                    paths["transcripts"],
                    [r.stem for r in rows],
                    test_dir=paths.get("test", ""),
                )
            except Exception:
                pass

        missing_errs = validate_clips_for_event(all_raw_clips, event_root)
        warnings.extend(missing_errs)
        placeholders = has_placeholder_names(manifest_data)
        if placeholders:
            warnings.append(f"Placeholder speaker name(s) found: {', '.join(placeholders)}")

        totals = compute_totals(rows)
        test_ok = TranscriptionManager.is_test_approved(paths["scribe"])
        return LoadedEvent(
            event_root=event_root,
            event_id=get_manifest_event_id(manifest_data),
            manifest_data=manifest_data,
            paths=paths,
            clips=rows,
            totals=totals,
            warnings=warnings,
            test_approved=test_ok,
        )

    def worker_load_event_clips(
        self,
        emit_progress: Callable[[int, str], None],
        _token: Any,
        event_root: str,
        glossary_text: str = "",
        alias_to_name: Optional[Dict[str, str]] = None,
    ) -> LoadedEvent:
        emit_progress(25, "Reading manifest and clip state...")
        loaded = self.load_event_clips(event_root, glossary_text=glossary_text, alias_to_name=alias_to_name)
        emit_progress(100, f"Loaded {len(loaded.clips)} clip(s).")
        return loaded

    def approve_clips(self, event_root: str, stems: Sequence[str], approved: bool = True) -> Tuple[int, str]:
        """Approve/unapprove completed clips. Works while vault is LOCKED."""
        paths = derive_event_paths(event_root)
        state_path = paths["state"]
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not approved:
            clear_multiple_clip_approvals(state_path, list(stems))
            return len(stems), f"Cleared approval for {len(stems)} clip(s)."
        approvals: Dict[str, dict] = {}
        for stem in stems:
            txt_p = os.path.join(paths["transcripts"], f"{stem}.txt")
            if not is_completed_transcript_file(txt_p):
                alt_p = os.path.join(paths["test"], f"{stem}.txt")
                if is_completed_transcript_file(alt_p):
                    txt_p = alt_p
                else:
                    continue
            h = compute_transcript_hash(txt_p) or ""
            approvals[stem] = {"approved": True, "transcript_hash": h, "approved_at": now_str}
        if approvals:
            set_multiple_clip_approvals(state_path, approvals)
        return len(approvals), f"Approved {len(approvals)} completed clip(s)."

    def combine_approved(
        self,
        event_root: str,
        manifest_data: Dict[str, Any],
        alias_to_name: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Combine completed transcripts per speaker. Works while vault is LOCKED."""
        return build_combined_transcripts(
            event_root=event_root,
            manifest_data=manifest_data,
            alias_to_name=alias_to_name if self.vault.is_unlocked() else None,
        )

    def worker_cloud_test(
        self,
        emit_progress: Callable[[int, str], None],
        _token: Any,
        model_id: str = "nvidia/parakeet-tdt-0.6b-v2",
    ) -> Tuple[bool, str]:
        """Real cloud preflight connectivity test using cloud_engine (no synthetic stub)."""
        allowed, msg, _needs = self.check_vault_gate(action="running cloud test")
        if not allowed:
            return False, msg

        spec = resolve_model_job_spec(model_id)
        emit_progress(35, f"Testing cloud endpoint ({spec['display_name']})...")

        if self._custom_cloud_test_fn is not None:
            ok, out = self._custom_cloud_test_fn(spec["model_id"])
            safe_out = mask_secrets(out)
            emit_progress(100, "Cloud test complete." if ok else "Cloud test failed.")
            self.append_log(f"Cloud test ({spec['model_id']}): {safe_out}")
            return ok, safe_out

        if spec["engine"] != "cloud" or spec["cloud_profile_obj"] is None:
            out = f"{spec['display_name']} is a local model — no cloud connection test required."
            emit_progress(100, out)
            self.append_log(out)
            return True, out

        api_key, found, source = cloud_engine.get_nvidia_api_key_info()
        if found != "yes" or not api_key:
            out = "NVIDIA_API_KEY not found in environment or Build\\.env. Add it before running cloud transcription."
            emit_progress(100, "Cloud key missing.")
            self.append_log(f"Cloud test ({spec['model_id']}): {out}")
            return False, out

        ok, msg_out = cloud_engine.test_riva_connection(api_key, spec["cloud_profile_obj"])
        safe_out = mask_secrets(msg_out, extra_secrets=(api_key,))
        emit_progress(100, "Cloud test passed." if ok else "Cloud test failed.")
        self.append_log(f"Cloud test ({spec['model_id']}, key source={source}): {safe_out}")
        return ok, safe_out

    def worker_run_transcription(
        self,
        emit_progress: Callable[[int, str], None],
        token: Any,
        loaded: LoadedEvent,
        target_stems: Sequence[str],
        model_id: str = "whisper-medium",
        language: str = "en",
        action_label: str = "transcribing",
        on_clip_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        force_retranscribe: bool = False,
    ) -> Dict[str, Any]:
        """
        Execute transcription for *target_stems* outside the UI thread.
        - Maps model_id 1-to-1 to (engine, local_model, cloud_profile) like Tk Stage 3.
        - Vault gate enforced AT START only: locking mid-run NEVER interrupts active work.
        - On Re-transcribe, protects existing transcript/clusters/approval; restores on fail/cancel.
        - Writes full masked log to <event>\\scribe\\logs\\qt_run_<timestamp>.log.
        """
        allowed, msg, needs_setup = self.check_vault_gate(action=action_label)
        if not allowed:
            return {"ok": False, "vault_locked": True, "needs_setup": needs_setup, "message": msg, "results": []}

        spec = resolve_model_job_spec(model_id)
        api_key = ""
        if spec["engine"] == "cloud":
            api_key, _, _ = cloud_engine.get_nvidia_api_key_info()
        extra_secs = (api_key,) if api_key else ()

        self._cancel_event.clear()
        clips_by_stem = {c.stem: c for c in loaded.clips}
        selected = [clips_by_stem[s] for s in target_stems if s in clips_by_stem]
        if not selected:
            return {"ok": False, "message": "No matching clips selected.", "results": []}

        is_retranscribe = force_retranscribe or ("re-transcrib" in action_label.lower())
        backup_guard = _ClipBackupGuard(loaded.paths, [c.stem for c in selected]) if is_retranscribe else None
        if backup_guard is not None:
            backup_guard.capture()

        log_path = self._open_run_log(loaded)

        with self._lock:
            self._running = True
            self._overall_pct = 0.0
            self._active_clip = selected[0].name
            self._active_stage = "Starting..."
            self._clip_index = 1
            self._clip_total = len(selected)
            self._run_started_at = time.monotonic()
            self._run_elapsed_sec = 0.0

        self.append_log(
            f"Started {action_label}: {len(selected)} clip(s) | "
            f"engine={spec['engine']} | model={spec['model_id']} | lang={language}",
            extra_secrets=extra_secs,
        )
        results: List[Dict[str, Any]] = []
        cancelled = False
        succeeded = False
        last_error_line = ""
        error_lines_collected: List[str] = []
        completed_stems: set[str] = set()
        failed_stems: set[str] = set()
        active_stem: str = selected[0].stem

        def _mark_unfinished_failed(short_reason: str) -> None:
            targets_to_fail = [s for s in ([active_stem] if active_stem else []) if s not in completed_stems and s not in failed_stems]
            if not targets_to_fail:
                targets_to_fail = [c.stem for c in selected if c.stem not in completed_stems and c.stem not in failed_stems]
            with self._lock:
                for st in targets_to_fail:
                    self._pending_clip_updates[st] = {
                        "status": "Failed",
                        "progress_pct": 0.0,
                        "stage_label": "Failed",
                        "error_message": short_reason,
                    }
                    failed_stems.add(st)

        try:
            def _handle_event(ev: Dict[str, Any]) -> None:
                nonlocal last_error_line, active_stem
                etype = str(ev.get("type", ""))
                clip_name = str(ev.get("clip", ""))
                stem = os.path.splitext(clip_name)[0] if clip_name else ""
                if stem:
                    active_stem = stem

                if etype == "clip_start":
                    with self._lock:
                        self._active_clip = clip_name or self._active_clip
                        self._active_stage = "Starting"
                        if ev.get("index"):
                            self._clip_index = int(ev["index"])
                        if ev.get("total"):
                            self._clip_total = int(ev["total"])
                        if stem:
                            self._pending_clip_updates[stem] = {
                                "status": "Running",
                                "progress_pct": 0.0,
                                "stage_label": "Starting",
                            }
                elif etype == "clip_stage":
                    with self._lock:
                        self._active_clip = clip_name or self._active_clip
                        self._active_stage = str(ev.get("stage", self._active_stage))
                        if ev.get("index"):
                            self._clip_index = int(ev["index"])
                        if ev.get("total"):
                            self._clip_total = int(ev["total"])
                        if "overall_pct" in ev:
                            self._overall_pct = float(ev["overall_pct"])
                        if stem:
                            self._pending_clip_updates[stem] = {
                                "status": "Running",
                                "progress_pct": float(ev.get("clip_pct", ev.get("overall_pct", 0.0))),
                                "stage_label": self._active_stage,
                            }
                elif etype == "progress":
                    pct = ev.get("percent")
                    sub = str(ev.get("substage", "Transcribing"))
                    with self._lock:
                        self._active_clip = clip_name or self._active_clip
                        self._active_stage = sub
                        if ev.get("index"):
                            self._clip_index = int(ev["index"])
                        if ev.get("total"):
                            self._clip_total = int(ev["total"])
                        if pct is not None:
                            self._overall_pct = float(pct)
                        if stem:
                            upd: Dict[str, Any] = {"status": "Running", "stage_label": sub}
                            if pct is not None:
                                upd["progress_pct"] = float(pct)
                            self._pending_clip_updates[stem] = upd
                elif etype == "status":
                    s_msg = mask_secrets(str(ev.get("message", "")), extra_secrets=extra_secs)
                    with self._lock:
                        self._active_stage = s_msg
                    self.append_log(s_msg, extra_secrets=extra_secs)
                elif etype in ("error", "clip_error"):
                    raw_e = str(ev.get("message") or ev.get("error") or "")
                    e_msg = mask_secrets(raw_e, extra_secrets=extra_secs)
                    if is_benign_warning(e_msg):
                        self.append_log(e_msg, extra_secrets=extra_secs, is_warning=True)
                    else:
                        last_error_line = e_msg
                        error_lines_collected.append(e_msg)
                        self.append_log(f"ERROR: {e_msg}", extra_secrets=extra_secs, is_warning=False)
                        if stem:
                            friendly_clip, _ = classify_worker_error(e_msg, extra_secrets=extra_secs)
                            with self._lock:
                                self._pending_clip_updates[stem] = {
                                    "status": "Failed",
                                    "progress_pct": 0.0,
                                    "stage_label": "Failed",
                                    "error_message": friendly_clip,
                                }
                            failed_stems.add(stem)
                elif etype in ("clip_done", "clip_complete"):
                    if stem:
                        completed_stems.add(stem)
                        with self._lock:
                            self._pending_clip_updates[stem] = {
                                "status": "Done",
                                "progress_pct": 100.0,
                                "stage_label": "Done",
                            }
                elif etype in ("log", "raw_log", "run_summary"):
                    msg_txt = str(ev.get("message", ""))
                    is_w = is_benign_warning(msg_txt)
                    self.append_log(msg_txt, extra_secrets=extra_secs, is_warning=is_w)
                    if not is_w and any(k in msg_txt.lower() for k in ("traceback", "error:", "exception", "outofmemory")):
                        error_lines_collected.append(mask_secrets(msg_txt, extra_secrets=extra_secs))

                if on_clip_event is not None:
                    on_clip_event(ev)

            if self._custom_transcribe_fn is not None:
                out = self._custom_transcribe_fn(
                    loaded=loaded,
                    clips=selected,
                    model_id=spec["model_id"],
                    engine=spec["engine"],
                    local_model=spec["local_model"],
                    cloud_profile=spec["cloud_profile"],
                    language=language,
                    force_clips=[c.name for c in selected] if is_retranscribe else [],
                    emit_event=_handle_event,
                    cancel_event=self._cancel_event,
                    token=token,
                )
                cancelled = bool(self._cancel_event.is_set() or token.is_cancelled or out.get("cancelled"))
                results = list(out.get("results", []))
                succeeded = bool(out.get("ok", not cancelled)) and not cancelled
                if not succeeded and not cancelled:
                    raw_fail = str(out.get("message") or last_error_line or "")
                    friendly_err, details_txt = classify_worker_error(
                        raw_fail,
                        details_lines=error_lines_collected,
                        exit_code=out.get("exit_code"),
                        extra_secrets=extra_secs,
                    )
                    _mark_unfinished_failed(friendly_err)
                    with self._lock:
                        self._active_stage = "Failed"
                    return {
                        "ok": False,
                        "cancelled": False,
                        "message": friendly_err,
                        "friendly_error": friendly_err,
                        "error_details": details_txt,
                        "results": results,
                        "log_path": log_path,
                    }
                msg_out = mask_secrets(
                    str(out.get("message") or ("Completed." if succeeded else "Stopped by user.")),
                    extra_secrets=extra_secs,
                )
                with self._lock:
                    self._overall_pct = 100.0 if succeeded else self._overall_pct
                    self._active_stage = "Completed" if succeeded else "Cancelled"
                return {
                    "ok": succeeded,
                    "cancelled": cancelled,
                    "message": msg_out,
                    "results": results,
                    "log_path": log_path,
                }

            # Production subprocess path (CREATE_NO_WINDOW via popen_hidden in TranscriptionManager)
            job_clips = [c.raw_clip for c in selected]
            cfg_path = self.transcription_mgr.prepare_job_config(
                event_dict=loaded.manifest_data.get("event", {}),
                clips_to_run=job_clips,
                output_dir=loaded.paths["transcripts"],
                work_dir=os.path.join(loaded.paths["scribe"], "work"),
                log_dir=os.path.join(loaded.paths["scribe"], "logs"),
                language="en" if language == "auto" else language,
                model=spec["local_model"],
                resolved_paths=loaded.paths,
                test_dir=loaded.paths["test"],
                transcripts_dir=loaded.paths["transcripts"],
                force_clips=[c.name for c in selected] if is_retranscribe else [],
                state_dir=loaded.paths["state"],
                engine=spec["engine"],
                cloud_profile=spec["cloud_profile"],
                vault=self.vault,
            )
            env_override = {"NVIDIA_API_KEY": api_key} if api_key else None
            summary = self.transcription_mgr.run_worker_blocking(
                cfg_path,
                progress_callback=_handle_event,
                env=env_override,
                vault=self.vault,
            )
            cancelled = bool(self._cancel_event.is_set() or token.is_cancelled)
            failed_cnt = int((summary or {}).get("failed_count", 0) or 0)
            succeeded = (not cancelled) and (failed_cnt == 0)
            if not cancelled and failed_cnt > 0:
                friendly_err, details_txt = classify_worker_error(
                    last_error_line or f"{failed_cnt} clip(s) failed during transcription.",
                    details_lines=error_lines_collected,
                    extra_secrets=extra_secs,
                )
                _mark_unfinished_failed(friendly_err)
                with self._lock:
                    self._active_stage = "Failed"
                return {
                    "ok": False,
                    "cancelled": False,
                    "message": friendly_err,
                    "friendly_error": friendly_err,
                    "error_details": details_txt,
                    "summary": summary,
                    "results": results,
                    "log_path": log_path,
                }
            with self._lock:
                self._overall_pct = 100.0 if succeeded else self._overall_pct
                self._active_stage = "Completed" if succeeded else "Cancelled"
            return {
                "ok": succeeded,
                "cancelled": cancelled,
                "message": "Completed." if succeeded else "Stopped.",
                "summary": summary,
                "results": results,
                "log_path": log_path,
            }
        except Exception as exc:
            raw_err = mask_secrets(str(exc), extra_secrets=extra_secs)
            if last_error_line and last_error_line not in raw_err:
                raw_err = f"{raw_err}\n{last_error_line}"
            friendly_err, details_txt = classify_worker_error(
                raw_err,
                details_lines=error_lines_collected,
                extra_secrets=extra_secs,
            )
            err_cls, _ = cloud_engine.classify_cloud_error(exc, raw_err)
            offer_turbo = err_cls == cloud_engine.FAILOVER_FUNCTION_NOT_FOUND or "not found for account" in raw_err.lower()
            if offer_turbo:
                friendly_err = cloud_engine.UNAVAILABLE_MODEL_MESSAGE
            _mark_unfinished_failed(friendly_err)
            # Log concise error once (avoid duplicating in banner + header + log)
            if not error_lines_collected:
                self.append_log(f"ERROR: {friendly_err}", extra_secrets=extra_secs, is_warning=False)
            with self._lock:
                self._active_stage = "Failed"
            return {
                "ok": False,
                "cancelled": False,
                "message": friendly_err,
                "friendly_error": friendly_err,
                "error_details": details_txt,
                "offer_local_turbo": offer_turbo,
                "results": results,
                "log_path": log_path,
            }
        finally:
            if backup_guard is not None and not succeeded:
                backup_guard.restore()
                self.append_log("Re-transcribe did not complete — restored previous transcript, clusters, and approval state.")
            self.release_gpu()
            with self._lock:
                if self._run_started_at > 0.0:
                    self._run_elapsed_sec = max(0.0, time.monotonic() - self._run_started_at)
                self._running = False
            self._close_run_log()
            emit_progress(int(self._overall_pct), self._active_stage)

    def stop_run(self) -> None:
        """Stop active transcription run and free GPU/VRAM."""
        self._cancel_event.set()
        try:
            self.transcription_mgr.cancel()
        except Exception:
            pass
        self.release_gpu()
        self.append_log("Stop requested — worker cancelled & GPU freed.")

    def release_gpu(self) -> None:
        if self._custom_gpu_release_fn is not None:
            try:
                self._custom_gpu_release_fn()
            except Exception:
                pass
            return
        try:
            import sys as _sys

            torch_mod = _sys.modules.get("torch")
            if torch_mod is not None and torch_mod.cuda.is_available() and torch_mod.cuda.is_initialized():
                torch_mod.cuda.empty_cache()
        except Exception:
            pass
