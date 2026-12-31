"""
scribe_core/sample_selector.py

Automatic best-sample selection for Voice Vault v2 enrollment (Phase Q4.1 B1).

Security & design invariants:
- Pure Python / NumPy / SoundFile — ZERO Qt or Tk imports.
- Strictly in-memory audio extraction via extract_audio_in_memory() (zero plaintext audio on disk).
- Never stages or commits any sample automatically; returns ranked proposals for explicit user approval.
- Records source_file and time_range [start_sec, end_sec] so scripts/testbench/holdout.py excludes them.
- No heavy audio enhancement by default (avoids distorting speaker embeddings). Optional light
  scoring filter (DC removal + 1st-order 80 Hz high-pass) is used ONLY for SNR/noise scoring;
  stored candidate wav_bytes remain strictly unmodified.
- Never logs speaker names or raw embedding vectors.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import io
import math
import os
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import soundfile as sf

from scribe_core.audio_extractor import extract_audio_in_memory
from scribe_core.enrollment_manager import compute_cosine_similarity
from scribe_core.voice_quality_checker import (
    BORDERLINE_CLIPPING_RATIO,
    BORDERLINE_OVERLAP_SECONDS,
    BORDERLINE_SNR_DB,
    BRIEF_INTERJECTION_THRESHOLD_SECONDS,
    MAX_CLIPPING_RATIO,
    MAX_OVERLAP_SECONDS,
    MIN_AUDIO_RMS,
    MIN_SNR_DB,
    MIN_SPEECH_DURATION_SECONDS,
    QualityCheckResult,
    get_pyannote_pipeline,
)

DEFAULT_NUM_SAMPLES = 3
MAX_PROPOSED_SAMPLES = 5
TARGET_MIN_WINDOW_SEC = 15.0
TARGET_MAX_WINDOW_SEC = 40.0
DEFAULT_MIN_GAP_SEC = 5.0
MAX_MUSIC_FLATNESS_RATIO = 0.62


@dataclass
class DiarizationTurn:
    """One speaker turn in seconds relative to the extracted buffer (or full media)."""
    start_sec: float
    end_sec: float
    speaker: str

    @property
    def duration(self) -> float:
        return max(0.0, float(self.end_sec) - float(self.start_sec))


@dataclass
class SampleCandidate:
    """One scored, ranked candidate window proposed for user approval."""
    rank: int
    source_path: str
    start_sec: float
    end_sec: float
    duration_sec: float
    speech_duration_sec: float
    snr_db: float
    overlap_duration_sec: float
    other_speaker_duration_sec: float
    clipping_ratio: float
    loudness_rms: float
    spectral_flatness: float
    centroid_similarity: float
    score: float
    verdict: str  # "CLEAR_PASS", "BORDERLINE", "CLEAR_FAIL"
    reasons: List[str] = field(default_factory=list)
    filter_used: bool = False
    wav_bytes: bytes = b""
    audio_data: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.float32))
    embedding: Optional[np.ndarray] = None
    approved_by_user: bool = False
    rejected_by_user: bool = False

    def to_sample_source(self, sample_name: str = "") -> Dict[str, Any]:
        """Hold-out compatible metadata record for Vault v2 Zone 2."""
        src = os.path.abspath(self.source_path) if self.source_path else ""
        return {
            "sample_name": sample_name,
            "source_file": src,
            "source_name": os.path.basename(src) if src else "",
            "time_range": [round(float(self.start_sec), 3), round(float(self.end_sec), 3)],
            "quality_class": self.verdict,
            "snr_db": round(float(self.snr_db), 2),
        }

    def to_quality_report(self) -> QualityCheckResult:
        """Convert candidate metrics into a QualityCheckResult for staging compatibility."""
        passed = self.verdict == "CLEAR_PASS"
        is_borderline = self.verdict == "BORDERLINE"
        reason = "; ".join(self.reasons) if self.reasons else None
        return QualityCheckResult(
            passed=passed,
            verdict=self.verdict,
            is_borderline=is_borderline,
            can_override=is_borderline,
            duration_sec=self.duration_sec,
            speech_duration_sec=self.speech_duration_sec,
            snr_db=self.snr_db,
            speaker_count=1 if self.other_speaker_duration_sec < 0.05 else 2,
            overlap_duration_sec=self.overlap_duration_sec,
            clipping_ratio=self.clipping_ratio,
            loudness_rms=self.loudness_rms,
            failure_reason=reason if not passed else None,
            borderline_reasons=list(self.reasons) if is_borderline else [],
            speaker_breakdown=(
                {"PRIMARY": self.speech_duration_sec, "OTHER": self.other_speaker_duration_sec}
                if self.other_speaker_duration_sec > 0.01
                else {"PRIMARY": self.speech_duration_sec}
            ),
            metrics={"score": round(self.score, 2), "centroid_similarity": round(self.centroid_similarity, 4)},
        )


@dataclass
class SelectionResult:
    """Output of automatic best-sample selection."""
    source_path: str
    search_window: Optional[Tuple[float, float]]
    total_duration_sec: float
    dominant_speaker: str
    selected: List[SampleCandidate] = field(default_factory=list)
    backup_candidates: List[SampleCandidate] = field(default_factory=list)
    rejected_count: int = 0
    rejected_reasons: List[str] = field(default_factory=list)
    filter_used: bool = False
    filter_changed_selection: Optional[bool] = None


def apply_light_scoring_filter(audio_data: np.ndarray, sample_rate: int = 16000, cutoff_hz: float = 80.0) -> np.ndarray:
    """
    Lightweight DC-offset removal + 1st-order 80 Hz high-pass filter used ONLY for scoring.
    Never modifies stored/enrolled audio buffers so speaker embeddings stay undistorted.
    """
    if len(audio_data) < 2:
        return audio_data.astype(np.float32, copy=True)
    x = audio_data.astype(np.float32, copy=True)
    x -= float(np.mean(x))
    dt = 1.0 / float(max(1, sample_rate))
    rc = 1.0 / (2.0 * math.pi * max(1.0, float(cutoff_hz)))
    alpha = rc / (rc + dt)
    y = np.empty_like(x)
    y[0] = x[0]
    for i in range(1, len(x)):
        y[i] = alpha * (y[i - 1] + x[i] - x[i - 1])
    return y


def _encode_wav_bytes(audio_data: np.ndarray, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, np.asarray(audio_data, dtype=np.float32), int(sample_rate), format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _compute_snr_and_flatness(audio_data: np.ndarray, sample_rate: int) -> Tuple[float, float, float, float]:
    """
    Compute (snr_db, clipping_ratio, loudness_rms, spectral_flatness) from a 1D float32 array.
    """
    if len(audio_data) == 0:
        return 0.0, 0.0, 0.0, 1.0
    x = np.asarray(audio_data, dtype=np.float32)
    clipping_ratio = float(np.mean(np.abs(x) >= 0.99))
    loudness_rms = float(np.sqrt(np.mean(x * x) + 1e-12))

    frame_len = max(1, int(sample_rate * 0.03))
    n_frames = len(x) // frame_len
    if n_frames < 2:
        return 0.0, clipping_ratio, loudness_rms, 1.0

    frames = x[: n_frames * frame_len].reshape(n_frames, frame_len)
    frame_rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    sig_rms = float(np.percentile(frame_rms, 90))
    noise_rms = float(np.percentile(frame_rms, 15))
    snr_db = float(20.0 * math.log10(max(sig_rms, 1e-6) / max(noise_rms, 1e-6)))
    snr_db = max(0.0, min(60.0, snr_db))

    # Spectral flatness on voiced/active frames (noise/music-heavy windows sit closer to 1.0)
    active = frames[frame_rms >= max(MIN_AUDIO_RMS, noise_rms * 1.5)]
    if len(active) == 0:
        return snr_db, clipping_ratio, loudness_rms, 1.0
    win = np.hanning(frame_len).astype(np.float32)
    mag = np.abs(np.fft.rfft(active * win, axis=1)) + 1e-9
    geo = np.exp(np.mean(np.log(mag), axis=1))
    arith = np.mean(mag, axis=1)
    flatness = float(np.median(geo / np.maximum(arith, 1e-9)))
    return snr_db, clipping_ratio, loudness_rms, max(0.0, min(1.0, flatness))


def _default_diarize(audio_data: np.ndarray, sample_rate: int) -> List[DiarizationTurn]:
    """Use cached Pyannote pipeline when available; fall back to energy VAD single-speaker turns."""
    pipeline = get_pyannote_pipeline()
    if pipeline is not None:
        try:
            import torch

            tensor = torch.from_numpy(np.ascontiguousarray(audio_data, dtype=np.float32)).unsqueeze(0).to(pipeline.device)
            ann = pipeline({"waveform": tensor, "sample_rate": sample_rate})
            turns = [
                DiarizationTurn(start_sec=float(seg.start), end_sec=float(seg.end), speaker=str(spk))
                for seg, _, spk in ann.itertracks(yield_label=True)
                if float(seg.end) > float(seg.start)
            ]
            if turns:
                return turns
        except Exception:
            pass

    # Energy-based fallback VAD (for offline/test environments without Pyannote weights)
    frame_len = max(1, int(sample_rate * 0.03))
    n_frames = len(audio_data) // frame_len
    if n_frames == 0:
        return []
    frames = audio_data[: n_frames * frame_len].reshape(n_frames, frame_len)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    active = rms >= 0.015
    turns: List[DiarizationTurn] = []
    start_idx: Optional[int] = None
    for i, flag in enumerate(active):
        if flag and start_idx is None:
            start_idx = i
        elif not flag and start_idx is not None:
            if (i - start_idx) * 0.03 >= 0.5:
                turns.append(DiarizationTurn(start_idx * 0.03, i * 0.03, "SPEAKER_00"))
            start_idx = None
    if start_idx is not None and (n_frames - start_idx) * 0.03 >= 0.5:
        turns.append(DiarizationTurn(start_idx * 0.03, n_frames * 0.03, "SPEAKER_00"))
    return turns


def _dominant_speaker(turns: Sequence[DiarizationTurn]) -> Tuple[str, Dict[str, float]]:
    totals: Dict[str, float] = {}
    for t in turns:
        totals[t.speaker] = totals.get(t.speaker, 0.0) + t.duration
    if not totals:
        return "", {}
    dom = max(totals.items(), key=lambda kv: kv[1])[0]
    return dom, totals


def _turn_overlap_and_other(
    w_start: float,
    w_end: float,
    dom_speaker: str,
    turns: Sequence[DiarizationTurn],
) -> Tuple[float, float, float]:
    """Return (dom_speech_sec, overlap_sec, other_speaker_sec) within [w_start, w_end]."""
    dom_iv: List[Tuple[float, float]] = []
    other_iv: List[Tuple[float, float]] = []
    for t in turns:
        lo = max(w_start, float(t.start_sec))
        hi = min(w_end, float(t.end_sec))
        if hi <= lo:
            continue
        if t.speaker == dom_speaker:
            dom_iv.append((lo, hi))
        else:
            other_iv.append((lo, hi))

    def _merge(ivs: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
        out: List[Tuple[float, float]] = []
        for s, e in sorted(ivs):
            if out and s <= out[-1][1]:
                out[-1] = (out[-1][0], max(out[-1][1], e))
            else:
                out.append((s, e))
        return out

    m_dom = _merge(dom_iv)
    m_oth = _merge(other_iv)
    dom_sec = sum(e - s for s, e in m_dom)
    oth_sec = sum(e - s for s, e in m_oth)

    ov_sec = 0.0
    for ds, de in m_dom:
        for os_, oe in m_oth:
            lo = max(ds, os_)
            hi = min(de, oe)
            if hi > lo:
                ov_sec += hi - lo
    return dom_sec, ov_sec, oth_sec


def _build_candidate_windows(
    dom_speaker: str,
    turns: Sequence[DiarizationTurn],
    total_dur: float,
    target_min_sec: float,
    target_max_sec: float,
) -> List[Tuple[float, float]]:
    """Build candidate [start, end] windows of duration target_min_sec..target_max_sec."""
    dom_turns = sorted((t for t in turns if t.speaker == dom_speaker), key=lambda t: t.start_sec)
    if not dom_turns:
        return []

    # Merge adjacent dominant-speaker turns separated by <= 1.5 s
    merged: List[Tuple[float, float]] = []
    for t in dom_turns:
        s, e = max(0.0, t.start_sec), min(total_dur, t.end_sec)
        if e <= s:
            continue
        if merged and s - merged[-1][1] <= 1.5:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))

    # Window lengths centered on 25 s (inside 15..40 s target)
    ideal_len = min(target_max_sec, max(target_min_sec, 25.0))
    step = max(5.0, ideal_len * 0.5)
    windows: List[Tuple[float, float]] = []
    seen = set()

    for seg_s, seg_e in merged:
        seg_len = seg_e - seg_s
        if seg_len < min(MIN_SPEECH_DURATION_SECONDS, target_min_sec):
            continue
        if seg_len <= target_max_sec:
            key = (round(seg_s, 2), round(seg_e, 2))
            if key not in seen:
                seen.add(key)
                windows.append((seg_s, seg_e))
            continue
        cur = seg_s
        while cur + target_min_sec <= seg_e + 1e-6:
            end = min(seg_e, cur + ideal_len)
            if seg_e - end < 4.0 and (seg_e - cur) <= target_max_sec:
                end = seg_e
            key = (round(cur, 2), round(end, 2))
            if key not in seen and (end - cur) >= min(MIN_SPEECH_DURATION_SECONDS, target_min_sec):
                seen.add(key)
                windows.append((cur, end))
            if end >= seg_e:
                break
            cur += step
    return windows


def _classify_and_score(
    speech_sec: float,
    snr_db: float,
    overlap_sec: float,
    other_spk_sec: float,
    clipping_ratio: float,
    loudness_rms: float,
    flatness: float,
    centroid_sim: float,
    target_min_sec: float,
    target_max_sec: float,
) -> Tuple[str, float, List[str]]:
    """Return (verdict, composite_score_0_100, reasons)."""
    reasons: List[str] = []
    fail = False
    border = False

    if speech_sec < MIN_SPEECH_DURATION_SECONDS:
        fail = True
        reasons.append(f"Speech too short ({speech_sec:.1f}s < {MIN_SPEECH_DURATION_SECONDS:.0f}s)")
    elif speech_sec < target_min_sec:
        border = True
        reasons.append(f"Slightly short ({speech_sec:.1f}s < {target_min_sec:.0f}s target)")

    if loudness_rms < MIN_AUDIO_RMS:
        fail = True
        reasons.append(f"Audio too quiet (RMS {loudness_rms:.4f})")

    if snr_db < BORDERLINE_SNR_DB:
        fail = True
        reasons.append(f"Very low SNR ({snr_db:.1f} dB < {BORDERLINE_SNR_DB:.0f} dB)")
    elif snr_db < MIN_SNR_DB:
        border = True
        reasons.append(f"Borderline SNR ({snr_db:.1f} dB)")

    if overlap_sec > BORDERLINE_OVERLAP_SECONDS:
        fail = True
        reasons.append(f"Excessive overlap ({overlap_sec:.2f}s)")
    elif overlap_sec > MAX_OVERLAP_SECONDS:
        border = True
        reasons.append(f"Minor overlap ({overlap_sec:.2f}s)")

    if other_spk_sec >= BRIEF_INTERJECTION_THRESHOLD_SECONDS:
        fail = True
        reasons.append(f"Second speaker present ({other_spk_sec:.2f}s)")
    elif other_spk_sec > 0.1:
        border = True
        reasons.append(f"Brief interjection ({other_spk_sec:.2f}s)")

    if clipping_ratio > BORDERLINE_CLIPPING_RATIO:
        fail = True
        reasons.append(f"Severe clipping ({clipping_ratio * 100:.1f}%)")
    elif clipping_ratio > MAX_CLIPPING_RATIO:
        border = True
        reasons.append(f"Mild clipping ({clipping_ratio * 100:.2f}%)")

    if flatness > MAX_MUSIC_FLATNESS_RATIO:
        fail = True
        reasons.append(f"Noise/music-heavy spectrum (flatness {flatness:.2f})")

    verdict = "CLEAR_FAIL" if fail else ("BORDERLINE" if border else "CLEAR_PASS")

    # Composite 0..100 score
    ideal = 0.5 * (target_min_sec + target_max_sec)
    dur_score = max(0.0, min(1.0, speech_sec / max(1.0, target_min_sec)))
    if speech_sec > target_max_sec:
        dur_score = max(0.7, 1.0 - (speech_sec - target_max_sec) / max(10.0, ideal))
    snr_score = max(0.0, min(1.0, (snr_db - 6.0) / 22.0))
    clean_score = max(0.0, 1.0 - (overlap_sec * 0.6 + other_spk_sec * 0.45))
    sig_score = max(0.0, 1.0 - min(1.0, clipping_ratio * 40.0)) * max(0.0, 1.0 - max(0.0, flatness - 0.35))
    cons_score = max(0.0, min(1.0, (centroid_sim - 0.5) / 0.5))

    score = 100.0 * (
        0.25 * dur_score
        + 0.25 * snr_score
        + 0.20 * clean_score
        + 0.15 * sig_score
        + 0.15 * cons_score
    )
    if verdict == "BORDERLINE":
        score = min(score, 79.9)
    elif verdict == "CLEAR_FAIL":
        score = min(score, 39.9)
    return verdict, round(score, 2), reasons


def _pick_spread_candidates(
    ranked: Sequence[SampleCandidate],
    num_samples: int,
    min_gap_sec: float,
) -> Tuple[List[SampleCandidate], List[SampleCandidate]]:
    """Select top non-overlapping candidates separated by at least min_gap_sec."""
    chosen: List[SampleCandidate] = []
    remaining: List[SampleCandidate] = []
    pool = [c for c in ranked if c.verdict != "CLEAR_FAIL"]

    for cand in pool:
        if len(chosen) >= num_samples:
            remaining.append(cand)
            continue
        conflicts = any(
            not (cand.end_sec + min_gap_sec <= sel.start_sec or sel.end_sec + min_gap_sec <= cand.start_sec)
            for sel in chosen
        )
        if conflicts:
            remaining.append(cand)
        else:
            chosen.append(cand)

    for idx, c in enumerate(chosen, start=1):
        c.rank = idx
    for idx, c in enumerate(remaining, start=len(chosen) + 1):
        c.rank = idx
    return chosen, remaining


def _select_from_buffer(
    source_path: str,
    audio_data: np.ndarray,
    sample_rate: int,
    offset_sec: float,
    search_window: Optional[Tuple[float, float]],
    num_samples: int,
    target_min_sec: float,
    target_max_sec: float,
    min_gap_sec: float,
    apply_light_filter: bool,
    diarize_fn: Optional[Callable[[np.ndarray, int], List[DiarizationTurn]]],
    embed_fn: Optional[Callable[[np.ndarray, int], np.ndarray]],
    progress_callback: Optional[Callable[[str, float], None]],
    cancel_event: Optional[threading.Event],
) -> SelectionResult:
    def _cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    total_dur = len(audio_data) / float(max(1, sample_rate))
    if progress_callback:
        progress_callback("Detecting speech and speakers...", 30.0)
    turns = diarize_fn(audio_data, sample_rate) if diarize_fn is not None else _default_diarize(audio_data, sample_rate)
    if _cancelled():
        return SelectionResult(source_path, search_window, total_dur, "", rejected_reasons=["Cancelled."])

    dom_spk, _totals = _dominant_speaker(turns)
    if not dom_spk:
        return SelectionResult(
            source_path,
            search_window,
            total_dur,
            "",
            rejected_count=0,
            rejected_reasons=["No speech detected in the selected search window."],
            filter_used=apply_light_filter,
        )

    windows = _build_candidate_windows(dom_spk, turns, total_dur, target_min_sec, target_max_sec)
    if not windows:
        return SelectionResult(
            source_path,
            search_window,
            total_dur,
            dom_spk,
            rejected_count=0,
            rejected_reasons=["No dominant-speaker windows met the minimum speech length."],
            filter_used=apply_light_filter,
        )

    if progress_callback:
        progress_callback(f"Scoring {len(windows)} candidate window(s)...", 60.0)

    scoring_audio = apply_light_scoring_filter(audio_data, sample_rate) if apply_light_filter else audio_data
    raw_cands: List[SampleCandidate] = []
    embs_for_centroid: List[np.ndarray] = []

    for w_s, w_e in windows:
        if _cancelled():
            break
        i0 = max(0, int(round(w_s * sample_rate)))
        i1 = min(len(audio_data), int(round(w_e * sample_rate)))
        seg_raw = audio_data[i0:i1].astype(np.float32, copy=True)
        seg_score = scoring_audio[i0:i1].astype(np.float32, copy=False)
        dom_s, ov_s, oth_s = _turn_overlap_and_other(w_s, w_e, dom_spk, turns)
        snr_db, clip_r, rms, flat = _compute_snr_and_flatness(seg_score, sample_rate)

        emb: Optional[np.ndarray] = None
        if embed_fn is not None and dom_s >= MIN_SPEECH_DURATION_SECONDS and ov_s <= BORDERLINE_OVERLAP_SECONDS:
            try:
                emb = np.asarray(embed_fn(seg_raw, sample_rate), dtype=np.float32)
                if emb.size > 0:
                    embs_for_centroid.append(emb)
            except Exception:
                emb = None

        raw_cands.append(
            SampleCandidate(
                rank=0,
                source_path=source_path,
                start_sec=round(offset_sec + w_s, 3),
                end_sec=round(offset_sec + w_e, 3),
                duration_sec=round(w_e - w_s, 3),
                speech_duration_sec=round(dom_s, 3),
                snr_db=round(snr_db, 2),
                overlap_duration_sec=round(ov_s, 3),
                other_speaker_duration_sec=round(oth_s, 3),
                clipping_ratio=round(clip_r, 5),
                loudness_rms=round(rms, 5),
                spectral_flatness=round(flat, 4),
                centroid_similarity=1.0,
                score=0.0,
                verdict="CLEAR_FAIL",
                filter_used=apply_light_filter,
                wav_bytes=_encode_wav_bytes(seg_raw, sample_rate),
                audio_data=seg_raw,
                embedding=emb,
            )
        )

    centroid: Optional[np.ndarray] = None
    if embs_for_centroid:
        c_sum = np.sum(embs_for_centroid, axis=0)
        c_norm = float(np.linalg.norm(c_sum))
        centroid = (c_sum / c_norm) if c_norm > 1e-9 else c_sum

    rejected_count = 0
    rejected_reasons: List[str] = []
    for c in raw_cands:
        if centroid is not None and c.embedding is not None and len(c.embedding) == len(centroid):
            c.centroid_similarity = round(compute_cosine_similarity(c.embedding, centroid), 4)
        verdict, score, reasons = _classify_and_score(
            speech_sec=c.speech_duration_sec,
            snr_db=c.snr_db,
            overlap_sec=c.overlap_duration_sec,
            other_spk_sec=c.other_speaker_duration_sec,
            clipping_ratio=c.clipping_ratio,
            loudness_rms=c.loudness_rms,
            flatness=c.spectral_flatness,
            centroid_sim=c.centroid_similarity,
            target_min_sec=target_min_sec,
            target_max_sec=target_max_sec,
        )
        c.verdict = verdict
        c.score = score
        c.reasons = reasons
        if verdict == "CLEAR_FAIL":
            rejected_count += 1
            if reasons:
                rejected_reasons.extend(reasons)

    ranked = sorted(raw_cands, key=lambda c: (0 if c.verdict == "CLEAR_PASS" else (1 if c.verdict == "BORDERLINE" else 2), -c.score))
    chosen, backup = _pick_spread_candidates(ranked, num_samples=num_samples, min_gap_sec=min_gap_sec)
    if progress_callback:
        progress_callback("Selection complete.", 100.0)
    return SelectionResult(
        source_path=source_path,
        search_window=search_window,
        total_duration_sec=round(total_dur, 3),
        dominant_speaker=dom_spk,
        selected=chosen,
        backup_candidates=backup,
        rejected_count=rejected_count,
        rejected_reasons=sorted(set(rejected_reasons)),
        filter_used=apply_light_filter,
    )


def select_best_samples(
    source_media_path: str,
    search_window: Optional[Tuple[float, float]] = None,
    num_samples: int = DEFAULT_NUM_SAMPLES,
    target_min_sec: float = TARGET_MIN_WINDOW_SEC,
    target_max_sec: float = TARGET_MAX_WINDOW_SEC,
    min_gap_sec: float = DEFAULT_MIN_GAP_SEC,
    apply_light_filter: bool = False,
    compare_filter_effect: bool = False,
    extract_fn: Optional[Callable[..., bytes]] = None,
    diarize_fn: Optional[Callable[[np.ndarray, int], List[DiarizationTurn]]] = None,
    embed_fn: Optional[Callable[[np.ndarray, int], np.ndarray]] = None,
    audio_override: Optional[Tuple[np.ndarray, int]] = None,
    progress_callback: Optional[Callable[[str, float], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> SelectionResult:
    """
    Propose the best non-overlapping voice samples from a media file (or in-memory buffer).
    Never stages or commits anything; user approval is required for every selected sample.
    """
    n_target = max(1, min(MAX_PROPOSED_SAMPLES, int(num_samples)))
    offset_sec = float(search_window[0]) if search_window else 0.0

    if audio_override is not None:
        audio_data, sr = audio_override
        audio_data = np.asarray(audio_data, dtype=np.float32)
        if audio_data.ndim > 1:
            audio_data = np.mean(audio_data, axis=1).astype(np.float32)
        if search_window is not None:
            s_i = max(0, int(round(search_window[0] * sr)))
            e_i = min(len(audio_data), int(round(search_window[1] * sr)))
            audio_data = audio_data[s_i:e_i]
    else:
        if progress_callback:
            progress_callback("Extracting audio in memory...", 10.0)
        extractor = extract_fn or extract_audio_in_memory
        wav_bytes = extractor(source_media_path, time_range=search_window, cancel_event=cancel_event)
        audio_data, sr = sf.read(io.BytesIO(wav_bytes))
        if audio_data.ndim > 1:
            audio_data = np.mean(audio_data, axis=1)
        audio_data = audio_data.astype(np.float32)

    result = _select_from_buffer(
        source_path=source_media_path,
        audio_data=audio_data,
        sample_rate=int(sr),
        offset_sec=offset_sec,
        search_window=search_window,
        num_samples=n_target,
        target_min_sec=target_min_sec,
        target_max_sec=target_max_sec,
        min_gap_sec=min_gap_sec,
        apply_light_filter=apply_light_filter,
        diarize_fn=diarize_fn,
        embed_fn=embed_fn,
        progress_callback=progress_callback,
        cancel_event=cancel_event,
    )

    if compare_filter_effect:
        alt = _select_from_buffer(
            source_path=source_media_path,
            audio_data=audio_data,
            sample_rate=int(sr),
            offset_sec=offset_sec,
            search_window=search_window,
            num_samples=n_target,
            target_min_sec=target_min_sec,
            target_max_sec=target_max_sec,
            min_gap_sec=min_gap_sec,
            apply_light_filter=not apply_light_filter,
            diarize_fn=diarize_fn,
            embed_fn=embed_fn,
            progress_callback=None,
            cancel_event=cancel_event,
        )
        base_ranges = [(c.start_sec, c.end_sec) for c in result.selected]
        alt_ranges = [(c.start_sec, c.end_sec) for c in alt.selected]
        result.filter_changed_selection = base_ranges != alt_ranges
    return result
