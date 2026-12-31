"""
scribe_core/stt_providers/chunker.py

Reuses cloud_engine.plan_cloud_chunks() and dedupe_overlap_words() while adding:
- Both seconds AND bytes enforcement per provider/model.
- In-memory encoding via hidden FFmpeg (mono 16 kHz FLAC or Opus/Ogg, zero raw
  temp uploads).
- Resumable per-chunk JSON state cache and exponential backoff retries.
- Strict consent guard (never sends audio when provider consent is OFF).
"""

from __future__ import annotations

import json
import os
import time
import wave
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from scribe_core import cloud_engine
from scribe_core.subprocess_utils import run_hidden
from .base import (
    AvailabilityStatus,
    STTProvider,
    STTProviderError,
    WordStamp,
    mask_api_keys,
)


def _wav_duration_sec(wav_path: str) -> float:
    try:
        with wave.open(wav_path, "rb") as wf:
            frames = wf.getnframes()
            sr = wf.getframerate() or 16000
            return float(frames) / float(sr)
    except Exception:
        return 0.0


def encode_audio_in_memory(
    ffmpeg_bin: str,
    input_path: str,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    output_format: str = "flac",
) -> bytes:
    """
    Extract & encode an audio slice purely in memory (mono 16 kHz FLAC, Opus/Ogg, or WAV).
    Uses run_hidden() so no console window ever flashes on Windows.
    """
    fmt = (output_format or "flac").lower().strip()
    cmd: List[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    if start_sec > 0.0:
        cmd += ["-ss", f"{start_sec:.3f}"]
    cmd += ["-i", input_path]
    if end_sec is not None and end_sec > start_sec:
        cmd += ["-t", f"{(end_sec - start_sec):.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000"]

    if fmt == "flac":
        cmd += ["-f", "flac", "pipe:1"]
    elif fmt in ("ogg", "opus"):
        cmd += ["-c:a", "libopus", "-b:a", "24k", "-f", "ogg", "pipe:1"]
    else:
        cmd += ["-acodec", "pcm_s16le", "-f", "wav", "pipe:1"]

    res = run_hidden(cmd, capture_output=True, check=False, timeout=120.0)
    if res.returncode != 0 or not res.stdout:
        stderr_txt = (res.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg in-memory encode ({fmt}) failed: {stderr_txt or res.returncode}")
    return res.stdout


def plan_provider_chunks(
    wav_path: str,
    max_seconds: Optional[float],
    max_bytes: Optional[int],
    audio_format: str = "flac",
    bytes_per_sec_estimate: Optional[float] = None,
) -> List[Tuple[float, float]]:
    """
    Compute silence-aware (start_sec, end_sec) chunks respecting BOTH max_seconds
    and max_bytes. Falls back to hard cuts with 1 s overlap when silence is absent.
    """
    total_dur = _wav_duration_sec(wav_path)
    if total_dur <= 0.0:
        return []

    eff_max_sec = float(max_seconds) if max_seconds and max_seconds > 0 else total_dur
    if max_bytes and max_bytes > 0:
        # Conservative upper-bound bitrate estimates so encoded chunks stay safely under max_bytes
        if bytes_per_sec_estimate is None:
            fmt = (audio_format or "flac").lower()
            if fmt == "wav":
                bytes_per_sec_estimate = 32_500.0  # 16 kHz mono 16-bit PCM + header
            elif fmt in ("ogg", "opus"):
                bytes_per_sec_estimate = 4_500.0   # 24 kbps Opus + overhead
            else:
                bytes_per_sec_estimate = 20_000.0  # conservative worst-case 16 kHz mono FLAC
        max_sec_by_bytes = max(10.0, (float(max_bytes) * 0.90) / float(bytes_per_sec_estimate))
        eff_max_sec = min(eff_max_sec, max_sec_by_bytes)

    if total_dur <= eff_max_sec:
        return [(0.0, round(total_dur, 3))]

    return cloud_engine.plan_cloud_chunks(wav_path, max_request_seconds=eff_max_sec)


def _split_range_halves(start_sec: float, end_sec: float, overlap_sec: float = 1.0) -> List[Tuple[float, float]]:
    mid = (start_sec + end_sec) / 2.0
    ov = min(overlap_sec, max(0.0, (end_sec - start_sec) * 0.05))
    return [(round(start_sec, 3), round(mid + ov / 2.0, 3)), (round(mid - ov / 2.0, 3), round(end_sec, 3))]


def transcribe_with_provider_chunked(
    provider: STTProvider,
    model_id: str,
    wav_path: str,
    api_key: str,
    ffmpeg_bin: str,
    is_allowed: bool,
    max_seconds: Optional[float] = None,
    max_bytes: Optional[int] = None,
    audio_format: Optional[str] = None,
    language: str = "en",
    glossary_terms: Optional[Sequence[str]] = None,
    resume_state_path: Optional[str] = None,
    encoder_fn: Optional[Callable[..., bytes]] = None,
    max_retries: int = 3,
    backoffs: Sequence[float] = (2.0, 4.0, 8.0),
    sleep_fn: Callable[[float], None] = time.sleep,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    status_callback: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    Transcribe *wav_path* via *provider* with seconds+bytes chunking, in-memory
    encoding, overlap dedupe, per-chunk retry/backoff, and resume cache.
    """
    caps = provider.capabilities
    if not caps.is_local and not is_allowed:
        raise STTProviderError(
            f"Audio sharing is OFF for {caps.display_name}. Enable it in Providers & Keys before sending audio.",
            status_class=AvailabilityStatus.CONSENT_REQUIRED,
            retryable=False,
        )

    eff_fmt = audio_format or caps.default_chunk_format or "flac"
    eff_max_sec = max_seconds if max_seconds is not None else caps.max_request_seconds
    eff_max_bytes = max_bytes if max_bytes is not None else caps.max_request_bytes
    encode = encoder_fn or encode_audio_in_memory

    pending = plan_provider_chunks(
        wav_path,
        max_seconds=eff_max_sec,
        max_bytes=eff_max_bytes,
        audio_format=eff_fmt,
    )
    if not pending:
        return {
            "provider": caps.provider_id,
            "model_id": model_id,
            "words": [],
            "segments": [],
            "chunks": 0,
            "uploaded_bytes": 0,
            "requests_count": 0,
            "resumed_chunks": 0,
            "cost_usd": 0.0,
        }

    cached: Dict[str, Dict[str, Any]] = {}
    if resume_state_path and os.path.isfile(resume_state_path):
        try:
            with open(resume_state_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                cached = loaded
        except Exception:
            cached = {}

    merged_words: List[cloud_engine.WordInfo] = []
    prev_end = 0.0
    uploaded_bytes = 0
    requests_count = 0
    resumed_chunks = 0
    total_cost_usd = 0.0

    # Dynamic queue allows halving a chunk on-the-fly if actual encoded bytes > eff_max_bytes
    queue_ranges: List[Tuple[float, float]] = list(pending)
    idx = 0
    while idx < len(queue_ranges):
        c_start, c_end = queue_ranges[idx]
        total = len(queue_ranges)
        key = f"{c_start:.3f}:{c_end:.3f}"

        if key in cached and isinstance(cached[key].get("words"), list):
            chunk_words = [
                cloud_engine.WordInfo(
                    word=str(w["word"]),
                    start_time=float(w["start_time"]),
                    end_time=float(w["end_time"]),
                )
                for w in cached[key]["words"]
            ]
            total_cost_usd += float(cached[key].get("cost_usd", 0.0))
            resumed_chunks += 1
            if progress_callback:
                progress_callback({
                    "stage": "transcribing",
                    "chunk_index": idx + 1,
                    "chunk_total": total,
                    "percent": round(10.0 + 80.0 * ((idx + 1) / total), 1),
                    "message": f"Resumed chunk {idx + 1}/{total} ({c_start:.1f}s–{c_end:.1f}s)",
                })
        else:
            if progress_callback:
                progress_callback({
                    "stage": "transcribing",
                    "chunk_index": idx + 1,
                    "chunk_total": total,
                    "percent": round(10.0 + 80.0 * (idx / total), 1),
                    "message": f"Transcribing chunk {idx + 1}/{total} ({c_start:.1f}s–{c_end:.1f}s)...",
                })
            c_bytes = encode(
                ffmpeg_bin=ffmpeg_bin,
                input_path=wav_path,
                start_sec=c_start,
                end_sec=c_end,
                output_format=eff_fmt,
            )
            if eff_max_bytes and len(c_bytes) > eff_max_bytes and (c_end - c_start) > 10.0:
                halves = _split_range_halves(c_start, c_end, overlap_sec=1.0)
                queue_ranges[idx : idx + 1] = halves
                continue

            if eff_max_bytes and len(c_bytes) > eff_max_bytes:
                raise STTProviderError(
                    f"Chunk {idx + 1}/{total} exceeds {caps.display_name} byte limit ({len(c_bytes)} > {eff_max_bytes}).",
                    status_class=AvailabilityStatus.SERVER_ERROR,
                    retryable=False,
                )

            last_exc: Optional[BaseException] = None
            chunk_res = None
            for attempt in range(max_retries):
                try:
                    requests_count += 1
                    chunk_res = provider.transcribe_chunk(
                        audio_bytes=c_bytes,
                        audio_format=eff_fmt,
                        model_id=model_id,
                        api_key=api_key,
                        language=language,
                        glossary_terms=list(glossary_terms) if glossary_terms else None,
                        status_callback=status_callback,
                    )
                    uploaded_bytes += len(c_bytes)
                    total_cost_usd += float(chunk_res.cost_usd)
                    break
                except STTProviderError as exc:
                    last_exc = exc
                    if not exc.retryable or attempt >= max_retries - 1:
                        raise STTProviderError(
                            f"Chunk {idx + 1}/{total} ({c_start:.1f}s–{c_end:.1f}s) failed: {exc}",
                            status_class=exc.status_class,
                            http_status=exc.http_status,
                            retryable=False,
                            extra_secrets=(api_key,),
                        ) from exc
                    wait_s = backoffs[min(attempt, len(backoffs) - 1)] if backoffs else 1.0
                    sleep_fn(wait_s)
                except Exception as exc:
                    safe = mask_api_keys(str(exc), extra_secrets=(api_key,))
                    raise STTProviderError(
                        f"Chunk {idx + 1}/{total} ({c_start:.1f}s–{c_end:.1f}s) failed: {safe}",
                        status_class=AvailabilityStatus.SERVER_ERROR,
                        extra_secrets=(api_key,),
                    ) from exc

            if chunk_res is None:
                raise STTProviderError(
                    f"Chunk {idx + 1}/{total} failed: {last_exc}",
                    status_class=AvailabilityStatus.SERVER_ERROR,
                    extra_secrets=(api_key,),
                )

            chunk_words = [
                cloud_engine.WordInfo(
                    word=w.word,
                    start_time=round(float(w.start_time) + c_start, 3),
                    end_time=round(float(w.end_time) + c_start, 3),
                )
                for w in chunk_res.words
            ]
            if resume_state_path:
                cached[key] = {
                    "start": c_start,
                    "end": c_end,
                    "cost_usd": float(chunk_res.cost_usd),
                    "words": [
                        {"word": w.word, "start_time": w.start_time, "end_time": w.end_time}
                        for w in chunk_words
                    ],
                }
                os.makedirs(os.path.dirname(resume_state_path), exist_ok=True)
                tmp = f"{resume_state_path}.tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(cached, fh)
                os.replace(tmp, resume_state_path)

        if not merged_words:
            merged_words = list(chunk_words)
        elif c_start < prev_end:
            merged_words = cloud_engine.dedupe_overlap_words(
                merged_words, chunk_words, overlap_start_sec=c_start, overlap_end_sec=prev_end
            )
        else:
            merged_words.extend(chunk_words)
        prev_end = max(prev_end, c_end)
        idx += 1

    # Remove resume cache once all chunks succeed
    if resume_state_path and os.path.isfile(resume_state_path):
        try:
            os.remove(resume_state_path)
        except OSError:
            pass

    segments = cloud_engine.build_segments_from_words(merged_words)
    return {
        "provider": caps.provider_id,
        "model_id": model_id,
        "words": merged_words,
        "segments": segments,
        "chunks": len(queue_ranges),
        "uploaded_bytes": uploaded_bytes,
        "requests_count": requests_count,
        "resumed_chunks": resumed_chunks,
        "cost_usd": round(total_cost_usd, 6),
    }
