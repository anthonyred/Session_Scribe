"""
scripts/testbench/build_synthetic_panel.py

Builds synthetic panel recordings (.wav, 16 kHz mono PCM) from held-out parts of solo clips:
- Automatically avoids all enrolment source time ranges stored in Vault Zone 2 (hold-out guard).
- Includes varied turn lengths (> 8 s long turns, 2.5-8 s medium turns, < 2.5 s short interjections),
  simultaneous two-speaker overlaps, optional noise at a chosen SNR (dB), and optional unknown speaker.
- Writes exact ground truth (.truth.json) beside the audio (and optionally in truth/).
- Uses speaker aliases / labels only (no personal names).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import soundfile as sf

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scribe_core.media_separator import VIDEO_EXTENSIONS
from scribe_core.subprocess_utils import run_hidden
from scribe_core.vault_v2 import VaultV2StorageEngine
from scripts.testbench.common import (
    DEFAULT_BENCH_ROOT,
    DEFAULT_SAMPLE_RATE,
    get_media_duration_seconds,
    load_mono_16k_audio,
    sha256_file,
    unlock_vault_through_app,
)
from scripts.testbench.holdout import (
    compute_held_out_intervals,
    find_holdout_overlaps,
    get_enrolled_holdout_info,
)


def _extract_held_out_slices(
    alias: str,
    media_path: str,
    desired_durations: Sequence[Tuple[str, float]],
    enrolled_ranges: Dict[str, List[Dict[str, Any]]],
    explicit_exclude: Sequence[Tuple[float, float]] = (),
    source_hash: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Slices non-overlapping segments of desired lengths strictly from held-out regions of media_path.
    """
    total_dur = get_media_duration_seconds(media_path)
    used_ranges: List[Tuple[float, float]] = list(explicit_exclude)
    media_base = os.path.basename(media_path).lower()
    media_abs = os.path.normcase(os.path.abspath(media_path))

    for entries in enrolled_ranges.values():
        for ent in entries:
            e_file = ent.get("source_file", "") or ""
            e_name = (ent.get("source_name") or os.path.basename(e_file)).lower()
            e_hash = ent.get("source_sha256", "")
            same = (
                (source_hash and e_hash and source_hash == e_hash)
                or (e_file and os.path.normcase(os.path.abspath(e_file)) == media_abs)
                or (e_name and e_name == media_base)
            )
            tr = ent.get("time_range")
            if same and tr and len(tr) >= 2:
                used_ranges.append((float(tr[0]), float(tr[1])))

    free_intervals = compute_held_out_intervals(total_dur, used_ranges, min_duration_sec=1.2)
    if not free_intervals:
        raise ValueError(
            f"Hold-out guard: No held-out audio remaining in '{media_path}' after excluding enrolment ranges {used_ranges}."
        )

    pcm_full, sr = load_mono_16k_audio(media_path)
    slices: List[Dict[str, Any]] = []
    # Maintain cursor over free intervals
    avail = [[s, e] for s, e in free_intervals]

    for turn_kind, want_dur in desired_durations:
        picked = None
        for idx, span in enumerate(avail):
            span_len = span[1] - span[0]
            if span_len >= want_dur:
                s0 = span[0]
                s1 = round(s0 + want_dur, 3)
                span[0] = round(s1 + 0.1, 3)
                picked = (s0, s1)
                break
        if picked is None:
            # Fallback to longest remaining held-out span >= 1.2s
            avail_sorted = sorted(enumerate(avail), key=lambda x: x[1][1] - x[1][0], reverse=True)
            if avail_sorted and (avail_sorted[0][1][1] - avail_sorted[0][1][0]) >= 1.2:
                idx, span = avail_sorted[0]
                s0 = span[0]
                s1 = round(min(span[1], s0 + want_dur), 3)
                span[0] = round(s1 + 0.1, 3)
                picked = (s0, s1)
            else:
                raise ValueError(
                    f"Insufficient held-out audio in '{media_path}' for {turn_kind} ({want_dur:.2f}s)."
                )

        # Double-check against hold-out guard
        overlaps = find_holdout_overlaps(media_path, picked[0], picked[1], enrolled_ranges, source_sha256=source_hash)
        if overlaps:
            raise ValueError(f"Hold-out guard violation on {media_path} [{picked[0]}, {picked[1]}]: {overlaps}")

        i0 = int(round(picked[0] * sr))
        i1 = min(len(pcm_full), int(round(picked[1] * sr)))
        seg_pcm = pcm_full[i0:i1]
        if len(seg_pcm) == 0:
            raise ValueError(f"Empty audio slice extracted from {media_path} [{picked[0]}, {picked[1]}].")

        slices.append({
            "alias": alias,
            "turn_type": turn_kind,
            "source_file": os.path.abspath(media_path),
            "source_start": round(picked[0], 3),
            "source_end": round(picked[1], 3),
            "duration": round(len(seg_pcm) / float(sr), 3),
            "pcm": seg_pcm.astype(np.float32),
        })
    return slices


def add_noise_at_snr(signal: np.ndarray, snr_db: float, rng: random.Random) -> np.ndarray:
    """Mixes white Gaussian noise into signal so active speech achieves target SNR in dB."""
    if len(signal) == 0:
        return signal
    active = signal[np.abs(signal) > 1e-4]
    sig_rms = float(np.sqrt(np.mean(active ** 2))) if len(active) > 0 else float(np.sqrt(np.mean(signal ** 2)))
    if sig_rms <= 1e-9:
        return signal
    np_rng = np.random.default_rng(rng.randint(0, 2**31 - 1))
    noise = np_rng.standard_normal(len(signal)).astype(np.float32)
    noise_rms = float(np.sqrt(np.mean(noise ** 2))) or 1.0
    target_noise_rms = sig_rms / (10.0 ** (float(snr_db) / 20.0))
    scaled_noise = noise * (target_noise_rms / noise_rms)
    mixed = signal + scaled_noise
    peak = float(np.max(np.abs(mixed)))
    if peak > 0.99:
        mixed = (mixed / peak) * 0.98
    return mixed.astype(np.float32)


def build_synthetic_panel(
    solo_specs: Sequence[Dict[str, str]],
    output_audio_path: str,
    truth_path: Optional[str] = None,
    storage: Optional[VaultV2StorageEngine] = None,
    explicit_holdouts: Optional[Dict[str, Sequence[Tuple[float, float]]]] = None,
    unknown_spec: Optional[Dict[str, str]] = None,
    snr_db: Optional[float] = None,
    seed: int = 42,
    gap_sec: float = 0.4,
    turns_plan: Optional[Sequence[Tuple[str, float]]] = None,
) -> Dict[str, Any]:
    """
    Constructs a synthetic panel WAV and writes ground-truth provenance JSON.

    Args:
        solo_specs: Sequence of {"alias": "S01", "path": "..."}.
        output_audio_path: Target WAV path.
        truth_path: Optional secondary truth JSON path (truth is always written beside output_audio_path too).
        storage: Optional VaultV2StorageEngine (Zone 2 used for hold-out exclusion).
        explicit_holdouts: Optional {path_or_basename: [(start_s, end_s), ...]}.
        unknown_spec: Optional {"alias": "[Unknown]", "path": "..."} for un-enrolled speaker turns.
        snr_db: Optional target SNR in dB for additive noise.
        seed: Deterministic ordering/noise seed.
        gap_sec: Silence gap between turns.
        turns_plan: Optional list of (turn_kind, duration_sec) per speaker.
                    Defaults to [("long", 9.0), ("medium", 4.5), ("interjection", 1.5)].
    """
    if not solo_specs:
        raise ValueError("At least one solo clip spec is required.")

    rng = random.Random(seed)
    enrolled_ranges: Dict[str, List[Dict[str, Any]]] = {}
    if storage is not None:
        enrolled_ranges, _ = get_enrolled_holdout_info(storage)

    default_plan = list(turns_plan) if turns_plan else [
        ("normal", 9.0),
        ("normal", 4.5),
        ("interjection", 1.5),
    ]
    explicit_map = {os.path.normcase(k): list(v) for k, v in (explicit_holdouts or {}).items()}

    def _explicit_for(p: str) -> List[Tuple[float, float]]:
        return (
            explicit_map.get(os.path.normcase(os.path.abspath(p)), [])
            + explicit_map.get(os.path.basename(p).lower(), [])
        )

    speaker_slices: Dict[str, List[Dict[str, Any]]] = {}
    for spec in solo_specs:
        alias = str(spec["alias"]).strip()
        path = str(spec["path"])
        s_hash = sha256_file(path) if os.path.isfile(path) else None
        # Add an extra medium slice if overlaps will be generated
        plan_here = list(default_plan)
        if len(solo_specs) >= 2:
            plan_here.append(("overlap_src", 3.2))
        speaker_slices[alias] = _extract_held_out_slices(
            alias=alias,
            media_path=path,
            desired_durations=plan_here,
            enrolled_ranges=enrolled_ranges,
            explicit_exclude=_explicit_for(path),
            source_hash=s_hash,
        )

    unknown_slices: List[Dict[str, Any]] = []
    if unknown_spec:
        u_alias = str(unknown_spec.get("alias") or "[Unknown]").strip()
        u_path = str(unknown_spec["path"])
        u_hash = sha256_file(u_path) if os.path.isfile(u_path) else None
        unknown_slices = _extract_held_out_slices(
            alias=u_alias,
            media_path=u_path,
            desired_durations=[("unknown", 4.5), ("unknown", 1.6)],
            enrolled_ranges=enrolled_ranges,
            explicit_exclude=_explicit_for(u_path),
            source_hash=u_hash,
        )

    # Assemble single-speaker turns first, reserve overlap_src slices for overlap turns
    ordered_single: List[Dict[str, Any]] = []
    overlap_sources: List[Dict[str, Any]] = []
    for alias, sl_list in speaker_slices.items():
        for item in sl_list:
            if item["turn_type"] == "overlap_src":
                overlap_sources.append(item)
            else:
                ordered_single.append(item)
    ordered_single.extend(unknown_slices)
    rng.shuffle(ordered_single)

    sr = DEFAULT_SAMPLE_RATE
    gap_samples = int(round(gap_sec * sr))
    silence = np.zeros(gap_samples, dtype=np.float32)

    pcm_parts: List[np.ndarray] = []
    truth_turns: List[Dict[str, Any]] = []
    cursor_samples = 0

    def _append_turn(pcm_arr: np.ndarray, meta: Dict[str, Any]) -> None:
        nonlocal cursor_samples
        if cursor_samples > 0 and gap_samples > 0:
            pcm_parts.append(silence)
            cursor_samples += gap_samples
        start_s = cursor_samples / float(sr)
        end_s = (cursor_samples + len(pcm_arr)) / float(sr)
        pcm_parts.append(pcm_arr)
        cursor_samples += len(pcm_arr)
        entry = {
            "turn_id": len(truth_turns) + 1,
            "start": round(start_s, 3),
            "end": round(end_s, 3),
            "duration": round(end_s - start_s, 3),
            **meta,
        }
        truth_turns.append(entry)

    # Place half of single turns, then overlap(s), then rest of single turns
    mid_idx = len(ordered_single) // 2
    for idx, sl in enumerate(ordered_single):
        if idx == mid_idx and len(overlap_sources) >= 2:
            for j in range(0, len(overlap_sources) - 1, 2):
                a = overlap_sources[j]
                b = overlap_sources[j + 1]
                n = min(len(a["pcm"]), len(b["pcm"]))
                ov_pcm = (0.55 * a["pcm"][:n] + 0.55 * b["pcm"][:n]).astype(np.float32)
                dur_ov = n / float(sr)
                _append_turn(
                    ov_pcm,
                    {
                        "speakers": [a["alias"], b["alias"]],
                        "turn_type": "overlap",
                        "is_overlapping": True,
                        "is_unknown": False,
                        "source_file": a["source_file"],
                        "source_start": a["source_start"],
                        "source_end": round(a["source_start"] + dur_ov, 3),
                        "sources": [
                            {
                                "alias": a["alias"],
                                "source_file": a["source_file"],
                                "source_start": a["source_start"],
                                "source_end": round(a["source_start"] + dur_ov, 3),
                            },
                            {
                                "alias": b["alias"],
                                "source_file": b["source_file"],
                                "source_start": b["source_start"],
                                "source_end": round(b["source_start"] + dur_ov, 3),
                            },
                        ],
                        "text": f"Synthetic overlap between {a['alias']} and {b['alias']}.",
                    },
                )

        is_unk = sl["turn_type"] == "unknown"
        _append_turn(
            sl["pcm"],
            {
                "speakers": [sl["alias"]],
                "turn_type": sl["turn_type"],
                "is_overlapping": False,
                "is_unknown": is_unk,
                "source_file": sl["source_file"],
                "source_start": sl["source_start"],
                "source_end": sl["source_end"],
                "text": f"Synthetic {sl['turn_type']} turn by {sl['alias']} ({sl['duration']:.1f}s).",
            },
        )

    mixed_pcm = np.concatenate(pcm_parts) if pcm_parts else np.zeros(sr, dtype=np.float32)
    if snr_db is not None:
        mixed_pcm = add_noise_at_snr(mixed_pcm, float(snr_db), rng)

    out_abs = os.path.abspath(output_audio_path)
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    ext = os.path.splitext(out_abs)[1].lower()
    duration_sec = round(len(mixed_pcm) / float(sr), 3)

    if ext in VIDEO_EXTENSIONS:
        tmp_dir = tempfile.mkdtemp(prefix="synth_panel_")
        try:
            tmp_wav = os.path.join(tmp_dir, "audio.wav")
            sf.write(tmp_wav, mixed_pcm, sr, subtype="PCM_16")
            cmd = [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c=black:s=640x360:r=1:d={max(0.1, duration_sec):.3f}",
                "-i",
                tmp_wav,
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "stillimage",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                str(sr),
                "-ac",
                "1",
                "-shortest",
                "-movflags",
                "+faststart",
                out_abs,
            ]
            proc = run_hidden(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"ffmpeg failed while muxing synthetic panel video '{out_abs}': {proc.stderr[-400:]}"
                )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    else:
        sf.write(out_abs, mixed_pcm, sr, subtype="PCM_16")

    real_speakers = sorted({s["alias"] for s in solo_specs})
    truth_payload = {
        "version": "1.0",
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "panel_audio": out_abs,
        "panel_video": out_abs if ext in VIDEO_EXTENSIONS else "",
        "panel_audio_sha256": sha256_file(out_abs),
        "sample_rate": sr,
        "duration_sec": duration_sec,
        "snr_db": snr_db,
        "real_speakers": real_speakers,
        "unknown_included": bool(unknown_spec),
        "turns": truth_turns,
    }

    beside_truth = os.path.splitext(out_abs)[0] + ".truth.json"
    written_truths = [beside_truth]
    if truth_path and os.path.abspath(truth_path) != beside_truth:
        written_truths.append(os.path.abspath(truth_path))

    for tp in written_truths:
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        tmp = tp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(truth_payload, fh, indent=2)
        os.replace(tmp, tp)

    truth_payload["truth_paths"] = written_truths
    return truth_payload


def _parse_solo_arg(spec: str) -> Dict[str, str]:
    if "=" not in spec:
        raise ValueError(f"Expected 'ALIAS=PATH', got {spec!r}")
    alias, path = spec.split("=", 1)
    return {"alias": alias.strip(), "path": path.strip()}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build synthetic Stage-2-compatible panel video (.mp4 with plain black video + 16 kHz audio) or .wav + ground truth from held-out solo audio."
    )
    parser.add_argument("--bench-root", default=DEFAULT_BENCH_ROOT)
    parser.add_argument("--solo", action="append", required=True, help="Solo input as 'S01=path\\to\\clip.mp4' (repeatable).")
    parser.add_argument("--out", default=None, help="Output panel .mp4 (or .wav) path (defaults to <bench_root>\\panel\\synthetic_panel.mp4).")
    parser.add_argument("--truth-out", default=None, help="Optional second truth JSON path (defaults under <bench_root>\\truth\\).")
    parser.add_argument("--unknown", default=None, help="Optional un-enrolled speaker clip path.")
    parser.add_argument("--snr-db", type=float, default=None, help="Optional additive noise SNR in dB (e.g. 15).")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--vault-dir", default=None, help="Optional custom vault dir for Zone 2 hold-out check.")
    parser.add_argument("--check-vault", action="store_true", help="Prompt/check Voice Vault Zone 2 hold-out ranges.")
    parser.add_argument("--no-gui", action="store_true", help="Terminal passphrase prompt instead of Tk Unlock dialog.")
    args = parser.parse_args(argv)

    solo_specs = [_parse_solo_arg(s) for s in args.solo]
    out_media = args.out or os.path.join(args.bench_root, "panel", "synthetic_panel.mp4")
    stem = os.path.splitext(os.path.basename(out_media))[0]
    truth_out = args.truth_out or os.path.join(args.bench_root, "truth", f"{stem}.truth.json")
    unk_spec = {"alias": "[Unknown]", "path": args.unknown} if args.unknown else None

    vault = None
    storage = None
    if args.check_vault or args.vault_dir:
        vault, storage = unlock_vault_through_app(vault_dir=args.vault_dir, use_gui=not args.no_gui)

    try:
        res = build_synthetic_panel(
            solo_specs=solo_specs,
            output_audio_path=out_media,
            truth_path=truth_out,
            storage=storage,
            unknown_spec=unk_spec,
            snr_db=args.snr_db,
            seed=args.seed,
        )
        print(f"Built synthetic panel: {res['panel_audio']} ({res['duration_sec']:.2f}s, {len(res['turns'])} turns)")
        for tp in res["truth_paths"]:
            print(f"  Ground truth: {tp}")
    finally:
        if vault is not None:
            vault.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
