"""
scripts/testbench/score_run.py

Scores a completed Session Scribe run against ground truth (synthetic .truth.json
or human-filled .xlsx/.csv label sheet). Also supports the unknown-speaker test
(an enrolled speaker's clip matched against a roster omitting them).

Metrics are counted BOTH by lines (turns) and by speaking time (seconds):
1. Main summary table: Video | Real speakers | Detected | Lines checked | Correct | Wrong | Unidentified | Audience
2. Per-speaker results (lines & seconds)
3. Results by turn length: under 2.5 s, 2.5-8 s, over 8 s (lines & seconds)
4. Results for overlapping speech (lines & seconds)
5. Confusion table (lines & seconds)
6. Unknown-speaker test (clusters & speaking time rejected as [Unidentified] vs false accepts)

Hold-out guard: When Vault Zone 2 is available, excludes or flags any test/truth audio
that overlaps an enrolled sample_sources time range, and warns if metadata is missing.
Names appear ONLY in local report files inside <bench_root>\\reports\\ when explicitly resolved.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scribe_core.event_roster_manager import EventRosterManager
from scribe_core.identification_engine import IdentificationConfig, IdentificationEngine, SpeakerCluster
from scribe_core.quarantine_manager import QuarantineManager
from scribe_core.vault_v2 import VaultV2StorageEngine
from scripts.testbench.common import (
    DEFAULT_BENCH_ROOT,
    ensure_bench_dirs,
    parse_timestamp_to_seconds,
    parse_transcript_file,
    read_label_sheet,
    resolve_bench_event_id,
    resolve_bench_transcript,
    sha256_file,
    unlock_vault_through_app,
)
from scripts.testbench.holdout import filter_turns_against_holdout, get_enrolled_holdout_info


def _turn_length_bucket(dur_sec: float) -> str:
    if dur_sec < 2.5:
        return "under_2_5s"
    if dur_sec <= 8.0:
        return "2_5_to_8s"
    return "over_8s"


def _empty_bucket() -> Dict[str, Any]:
    return {
        "lines": 0,
        "correct": 0,
        "wrong": 0,
        "unidentified": 0,
        "audience": 0,
        "sec": 0.0,
        "sec_correct": 0.0,
        "sec_wrong": 0.0,
        "sec_unidentified": 0.0,
        "sec_audience": 0.0,
    }


def load_ground_truth(truth_path: str) -> Dict[str, Any]:
    """Loads ground truth from .truth.json OR a filled .xlsx/.csv label sheet."""
    ext = os.path.splitext(truth_path)[1].lower()
    if ext == ".json":
        with open(truth_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        turns = []
        for idx, t in enumerate(data.get("turns", []), start=1):
            spks = [str(s).strip() for s in t.get("speakers", []) if str(s).strip()]
            is_ov = bool(t.get("is_overlapping", False) or len(spks) > 1 or t.get("turn_type") == "overlap")
            is_unk = bool(t.get("is_unknown", False) or t.get("turn_type") == "unknown" or spks == ["[Unknown]"])
            s = float(t.get("start", 0.0))
            e = float(t.get("end", s))
            turns.append({
                "turn_id": t.get("turn_id", idx),
                "start": s,
                "end": max(s, e),
                "duration": max(0.0, float(t.get("duration", e - s))),
                "speakers": spks or ["[Unknown]"],
                "is_overlapping": is_ov,
                "is_unknown": is_unk,
                "source_file": t.get("source_file", ""),
                "source_start": t.get("source_start", s),
                "source_end": t.get("source_end", e),
                "sources": t.get("sources", []),
                "text": t.get("text", ""),
            })
        return {
            "kind": "synthetic_json",
            "panel_audio": data.get("panel_audio", ""),
            "panel_audio_sha256": data.get("panel_audio_sha256", ""),
            "real_speakers": data.get("real_speakers") or sorted({s for t in turns if not t["is_unknown"] for s in t["speakers"]}),
            "turns": turns,
            "unlabelled_skipped": 0,
        }

    # Label sheet (.xlsx or .csv)
    rows = read_label_sheet(truth_path)
    turns = []
    unlabelled = 0
    real_spks = set()
    for idx, row in enumerate(rows, start=1):
        ans = str(row.get("true_speaker", "") or "").strip()
        if not ans:
            unlabelled += 1
            continue
        s = parse_timestamp_to_seconds(row.get("start", 0.0))
        e = parse_timestamp_to_seconds(row.get("end", s))
        dur = max(0.0, e - s)
        low = ans.lower()
        is_ov = low in ("[overlapping]", "overlapping", "overlap") or ("," in ans and not low.startswith("["))
        is_unk = low in ("[unknown]", "unknown", "[audience]", "audience")
        if is_ov and "," in ans:
            spks = [p.strip() for p in ans.split(",") if p.strip()]
        else:
            spks = ["[Overlapping]"] if is_ov else [ans]
        if not is_unk and not is_ov:
            real_spks.update(spks)
        turns.append({
            "turn_id": row.get("turn_id", idx),
            "start": s,
            "end": max(s, e),
            "duration": dur,
            "speakers": spks,
            "is_overlapping": is_ov,
            "is_unknown": is_unk,
            "text": str(row.get("text_snippet", "") or ""),
        })
    return {
        "kind": "label_sheet",
        "panel_audio": "",
        "real_speakers": sorted(real_spks),
        "turns": turns,
        "unlabelled_skipped": unlabelled,
    }


def _norm_label(lbl: str, alias_to_name: Optional[Dict[str, str]] = None) -> str:
    s = str(lbl or "").strip()
    if not s:
        return "[Unidentified]"
    if alias_to_name and s in alias_to_name:
        return alias_to_name[s]
    return s


def _best_matching_prediction(
    truth_start: float,
    truth_end: float,
    pred_turns: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    best = None
    best_ov = 0.0
    for p in pred_turns:
        lo = max(truth_start, float(p.get("start", 0.0)))
        hi = min(truth_end, float(p.get("end", 0.0)))
        ov = hi - lo
        if ov > best_ov:
            best_ov = ov
            best = p
    return best


def score_segments_against_truth(
    pred_turns: Sequence[Dict[str, Any]],
    truth_data: Dict[str, Any],
    video_name: str = "panel",
    storage: Optional[VaultV2StorageEngine] = None,
    alias_to_name: Optional[Dict[str, str]] = None,
    holdout_mode: str = "exclude",
    default_source_file: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Core scoring function shared by score_run and sweep_thresholds.
    """
    truth_turns = list(truth_data.get("turns", []))
    holdout_flagged: List[Dict[str, Any]] = []
    holdout_warnings: List[str] = []

    if storage is not None:
        enrolled_ranges, _missing = get_enrolled_holdout_info(storage)
        src_hashes = {}
        panel_audio = truth_data.get("panel_audio") or default_source_file or ""
        if panel_audio and os.path.isfile(panel_audio):
            src_hashes[os.path.normcase(os.path.abspath(panel_audio))] = (
                truth_data.get("panel_audio_sha256") or sha256_file(panel_audio)
            )
        for t in truth_turns:
            sf_p = t.get("source_file", "")
            if sf_p and os.path.isfile(sf_p):
                nk = os.path.normcase(os.path.abspath(sf_p))
                if nk not in src_hashes:
                    src_hashes[nk] = sha256_file(sf_p)
        truth_turns, holdout_flagged, holdout_warnings = filter_turns_against_holdout(
            truth_turns,
            enrolled_ranges,
            default_source_file=panel_audio or None,
            source_hashes=src_hashes,
            mode=holdout_mode,
        )

    totals = _empty_bucket()
    by_speaker: Dict[str, Dict[str, Any]] = {}
    by_length = {
        "under_2_5s": _empty_bucket(),
        "2_5_to_8s": _empty_bucket(),
        "over_8s": _empty_bucket(),
    }
    overlap_stats = {
        "lines": 0,
        "detected": 0,
        "missed": 0,
        "false_overlap": 0,
        "sec": 0.0,
        "sec_detected": 0.0,
        "sec_missed": 0.0,
        "sec_false_overlap": 0.0,
    }
    confusion: Dict[str, Dict[str, Dict[str, Any]]] = {}
    unknown_stats = {
        "lines": 0,
        "rejected": 0,
        "false_accepts": 0,
        "sec": 0.0,
        "sec_rejected": 0.0,
        "sec_false_accepts": 0.0,
    }

    detected_labels = set()
    for p in pred_turns:
        lbl = _norm_label(p.get("label", ""), alias_to_name)
        if lbl not in ("[Unidentified]", "[Audience]", "[Overlapping]"):
            detected_labels.add(lbl)

    real_speakers_norm = {_norm_label(s, alias_to_name) for s in truth_data.get("real_speakers", [])}

    for t in truth_turns:
        t_start = float(t["start"])
        t_end = float(t["end"])
        t_dur = max(0.0, float(t.get("duration", t_end - t_start)))
        is_ov_truth = bool(t.get("is_overlapping", False))
        is_unk_truth = bool(t.get("is_unknown", False))
        true_spks = [_norm_label(s, alias_to_name) for s in t.get("speakers", [])]
        true_key = "[Overlapping]" if is_ov_truth else ("[Unknown]" if is_unk_truth else true_spks[0])

        pred = _best_matching_prediction(t_start, t_end, pred_turns)
        if pred is None:
            pred_label = "[Unidentified]"
            pred_is_ov = False
        else:
            pred_is_ov = bool(pred.get("is_overlapping", False))
            pred_label = "[Overlapping]" if pred_is_ov else _norm_label(pred.get("label", ""), alias_to_name)

        outcome = "wrong"
        if is_ov_truth:
            overlap_stats["lines"] += 1
            overlap_stats["sec"] += t_dur
            if pred_is_ov:
                outcome = "correct"
                overlap_stats["detected"] += 1
                overlap_stats["sec_detected"] += t_dur
            elif pred_label == "[Unidentified]":
                outcome = "unidentified"
                overlap_stats["missed"] += 1
                overlap_stats["sec_missed"] += t_dur
            elif pred_label == "[Audience]":
                outcome = "audience"
                overlap_stats["missed"] += 1
                overlap_stats["sec_missed"] += t_dur
            else:
                outcome = "wrong"
                overlap_stats["missed"] += 1
                overlap_stats["sec_missed"] += t_dur
        elif is_unk_truth:
            unknown_stats["lines"] += 1
            unknown_stats["sec"] += t_dur
            if pred_label in ("[Unidentified]", "[Audience]"):
                outcome = "correct"
                unknown_stats["rejected"] += 1
                unknown_stats["sec_rejected"] += t_dur
            else:
                outcome = "wrong"
                unknown_stats["false_accepts"] += 1
                unknown_stats["sec_false_accepts"] += t_dur
        else:
            if pred_is_ov:
                outcome = "wrong"
                overlap_stats["false_overlap"] += 1
                overlap_stats["sec_false_overlap"] += t_dur
            elif pred_label == "[Unidentified]":
                outcome = "unidentified"
            elif pred_label == "[Audience]":
                outcome = "audience"
            elif pred_label == true_key:
                outcome = "correct"
            else:
                outcome = "wrong"

        # Aggregate into totals, per-speaker, turn-length bucket, and confusion
        b_len = by_length[_turn_length_bucket(t_dur)]
        spk_bucket = by_speaker.setdefault(true_key, _empty_bucket())
        for bucket in (totals, b_len, spk_bucket):
            bucket["lines"] += 1
            bucket["sec"] += t_dur
            bucket[outcome] += 1
            bucket[f"sec_{outcome}"] += t_dur

        c_row = confusion.setdefault(true_key, {})
        c_cell = c_row.setdefault(pred_label, {"lines": 0, "sec": 0.0})
        c_cell["lines"] += 1
        c_cell["sec"] += t_dur

    # Round float seconds cleanly
    for b in [totals, *by_speaker.values(), *by_length.values()]:
        for k in ("sec", "sec_correct", "sec_wrong", "sec_unidentified", "sec_audience"):
            b[k] = round(float(b[k]), 3)
    for k in ("sec", "sec_detected", "sec_missed", "sec_false_overlap"):
        overlap_stats[k] = round(float(overlap_stats[k]), 3)
    for k in ("sec", "sec_rejected", "sec_false_accepts"):
        unknown_stats[k] = round(float(unknown_stats[k]), 3)
    for row in confusion.values():
        for cell in row.values():
            cell["sec"] = round(float(cell["sec"]), 3)

    summary_row = {
        "Video": video_name,
        "Real speakers": len(real_speakers_norm),
        "Detected": len(detected_labels),
        "Lines checked": totals["lines"],
        "Correct": totals["correct"],
        "Wrong": totals["wrong"],
        "Unidentified": totals["unidentified"],
        "Audience": totals["audience"],
        "Time checked (s)": totals["sec"],
        "Correct (s)": totals["sec_correct"],
        "Wrong (s)": totals["sec_wrong"],
        "Unidentified (s)": totals["sec_unidentified"],
        "Audience (s)": totals["sec_audience"],
    }

    return {
        "summary": summary_row,
        "per_speaker": by_speaker,
        "by_turn_length": by_length,
        "overlapping_speech": overlap_stats,
        "unknown_in_panel": unknown_stats,
        "confusion": confusion,
        "holdout": {
            "mode": holdout_mode,
            "overlapping_turns_count": len(holdout_flagged),
            "overlapping_turns": holdout_flagged,
            "warnings": holdout_warnings,
        },
        "unlabelled_skipped": truth_data.get("unlabelled_skipped", 0),
    }


def run_unknown_speaker_test(
    cluster_json_path: str,
    storage: VaultV2StorageEngine,
    excluded_spk_id: str,
    roster_items: Optional[List[Dict[str, Any]]] = None,
    config: Optional[IdentificationConfig] = None,
) -> Dict[str, Any]:
    """
    Tests an enrolled person's persisted cluster JSON against a closed-set roster that
    deliberately EXCLUDES excluded_spk_id. Expects [Unidentified] (not falsely matched).
    """
    with open(cluster_json_path, "r", encoding="utf-8") as fh:
        cdata = json.load(fh)

    clusters_list: List[SpeakerCluster] = []
    for c_id, c_info in cdata.get("clusters", {}).items():
        cent = c_info.get("centroid", [])
        turns = [tuple(t) for t in c_info.get("turn_intervals", [])]
        clusters_list.append(SpeakerCluster(
            cluster_id=c_id,
            clip_names=[cdata.get("clip_name", os.path.basename(cluster_json_path))],
            turn_intervals=turns,
            centroid=np.array(cent, dtype=np.float32) if cent else None,
            sample_count=int(c_info.get("sample_count", len(turns))),
            matched_alias="[Unidentified]",
            is_unidentified=True,
        ))

    if roster_items is None:
        bio_ids = [s for s in storage.list_biometric_ids(include_quarantined=False) if s != excluded_spk_id]
        roster_items = [
            {"alias": f"S{i:02d}", "spk_id": sid, "role": "Speaker"}
            for i, sid in enumerate(bio_ids, start=1)
        ]
    else:
        roster_items = [r for r in roster_items if r.get("spk_id") != excluded_spk_id]

    engine = IdentificationEngine(
        vault_storage=storage,
        quarantine_mgr=QuarantineManager(storage),
        config=config or IdentificationConfig(),
    )
    engine.match_roster(clusters_list, roster_items, is_solo=False)

    # Map segments to final attributions
    c_map = {c.cluster_id: c for c in clusters_list}
    lines_total = 0
    lines_rejected = 0
    lines_false_accept = 0
    sec_total = 0.0
    sec_rejected = 0.0
    sec_false_accept = 0.0
    false_matches: List[Dict[str, Any]] = []

    for seg in cdata.get("segments", []):
        if seg.get("is_overlapping"):
            continue
        dur = max(0.0, float(seg.get("end", 0.0)) - float(seg.get("start", 0.0)))
        cid = seg.get("cluster_id", "")
        cl = c_map.get(cid)
        lines_total += 1
        sec_total += dur
        if cl is None or cl.is_unidentified or cl.matched_alias in ("[Unidentified]", "[Audience]"):
            lines_rejected += 1
            sec_rejected += dur
        else:
            lines_false_accept += 1
            sec_false_accept += dur
            false_matches.append({
                "cluster_id": cid,
                "matched_alias": cl.matched_alias,
                "confidence": round(float(cl.confidence), 4),
            })

    return {
        "excluded_spk_id": excluded_spk_id,
        "roster_size": len(roster_items),
        "clusters_total": len(clusters_list),
        "clusters_rejected": sum(1 for c in clusters_list if c.is_unidentified),
        "clusters_false_accept": sum(1 for c in clusters_list if not c.is_unidentified),
        "lines_total": lines_total,
        "lines_rejected": lines_rejected,
        "lines_false_accept": lines_false_accept,
        "sec_total": round(sec_total, 3),
        "sec_rejected": round(sec_rejected, 3),
        "sec_false_accept": round(sec_false_accept, 3),
        "passed": (lines_false_accept == 0 and sum(1 for c in clusters_list if not c.is_unidentified) == 0),
        "false_matches": false_matches,
    }


def format_score_report_markdown(report: Dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        f"# Voice Identification Score Report — {s['Video']}",
        "",
        "## Summary Table",
        "| Video | Real speakers | Detected | Lines checked | Correct | Wrong | Unidentified | Audience | Time checked (s) | Correct (s) | Wrong (s) | Unidentified (s) | Audience (s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        f"| {s['Video']} | {s['Real speakers']} | {s['Detected']} | {s['Lines checked']} | {s['Correct']} | {s['Wrong']} | {s['Unidentified']} | {s['Audience']} | {s['Time checked (s)']:.2f} | {s['Correct (s)']:.2f} | {s['Wrong (s)']:.2f} | {s['Unidentified (s)']:.2f} | {s['Audience (s)']:.2f} |",
        "",
        "## Per-Speaker Results",
        "| Speaker | Lines | Correct | Wrong | Unidentified | Audience | Time (s) | Correct (s) | Wrong (s) | Unidentified (s) | Audience (s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for spk, b in sorted(report["per_speaker"].items()):
        lines.append(
            f"| {spk} | {b['lines']} | {b['correct']} | {b['wrong']} | {b['unidentified']} | {b['audience']} | "
            f"{b['sec']:.2f} | {b['sec_correct']:.2f} | {b['sec_wrong']:.2f} | {b['sec_unidentified']:.2f} | {b['sec_audience']:.2f} |"
        )

    lines.extend([
        "",
        "## Results by Turn Length",
        "| Turn Length | Lines | Correct | Wrong | Unidentified | Audience | Time (s) | Correct (s) | Wrong (s) | Unidentified (s) | Audience (s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    labels_map = {
        "under_2_5s": "Under 2.5 s",
        "2_5_to_8s": "2.5 - 8 s",
        "over_8s": "Over 8 s",
    }
    for key in ("under_2_5s", "2_5_to_8s", "over_8s"):
        b = report["by_turn_length"][key]
        lines.append(
            f"| {labels_map[key]} | {b['lines']} | {b['correct']} | {b['wrong']} | {b['unidentified']} | {b['audience']} | "
            f"{b['sec']:.2f} | {b['sec_correct']:.2f} | {b['sec_wrong']:.2f} | {b['sec_unidentified']:.2f} | {b['sec_audience']:.2f} |"
        )

    ov = report["overlapping_speech"]
    lines.extend([
        "",
        "## Overlapping Speech",
        f"- True overlap turns: **{ov['lines']}** (`{ov['sec']:.2f}s`), Detected: **{ov['detected']}** (`{ov['sec_detected']:.2f}s`), Missed: **{ov['missed']}** (`{ov['sec_missed']:.2f}s`), False overlap tags on non-overlap turns: **{ov['false_overlap']}** (`{ov['sec_false_overlap']:.2f}s`).",
        "",
        "## Confusion Table (lines / seconds)",
    ])
    all_preds = sorted({p for row in report["confusion"].values() for p in row.keys()})
    if all_preds:
        lines.append("| True \\\\ Predicted | " + " | ".join(all_preds) + " |")
        lines.append("|---|" + "|".join(["---:"] * len(all_preds)) + "|")
        for tspk, row in sorted(report["confusion"].items()):
            cells = []
            for p in all_preds:
                c = row.get(p)
                cells.append(f"{c['lines']} ({c['sec']:.1f}s)" if c else "0")
            lines.append(f"| {tspk} | " + " | ".join(cells) + " |")
    else:
        lines.append("(No turns checked)")

    if report.get("unknown_speaker_test"):
        uk = report["unknown_speaker_test"]
        lines.extend([
            "",
            "## Unknown-Speaker Test (Enrolled Clip vs Roster Omitting Them)",
            f"- Passed (0 false matches): **{uk['passed']}** | Clusters rejected: {uk['clusters_rejected']}/{uk['clusters_total']} | Lines rejected: {uk['lines_rejected']}/{uk['lines_total']} (`{uk['sec_rejected']:.2f}s` / `{uk['sec_total']:.2f}s`) | False accepts: {uk['lines_false_accept']} (`{uk['sec_false_accept']:.2f}s`)",
        ])

    ho = report["holdout"]
    if ho["overlapping_turns_count"] or ho["warnings"]:
        lines.extend([
            "",
            "## Hold-Out Guard",
            f"- Mode: `{ho['mode']}` | Overlapping enrolment turns handled: **{ho['overlapping_turns_count']}**",
        ])
        for w in ho["warnings"]:
            lines.append(f"- Warning: {w}")

    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Score a transcription run against ground truth or label sheet.")
    parser.add_argument("--transcript", default=None, help="Transcript .txt produced by Session Scribe (auto-detected from bench root if omitted).")
    parser.add_argument("--truth", required=True, help="Ground truth (.truth.json or filled .xlsx/.csv label sheet).")
    parser.add_argument("--bench-root", default=DEFAULT_BENCH_ROOT)
    parser.add_argument("--video-name", default=None)
    parser.add_argument("--holdout-mode", choices=("exclude", "flag"), default="exclude")
    parser.add_argument("--vault-dir", default=None)
    parser.add_argument("--event-id", default=None, help="Optional event_id (auto-detected from bench manifest.json if omitted).")
    parser.add_argument("--resolve-names", action="store_true", help="Resolve aliases to real names inside local Dev_Bench\\reports\\ only.")
    parser.add_argument("--unknown-cluster-json", default=None, help="Optional cluster JSON for unknown-speaker test.")
    parser.add_argument("--unknown-excluded-spk", default=None, help="spk_id deliberately omitted from roster during unknown test.")
    parser.add_argument("--no-gui", action="store_true", help="Terminal passphrase prompt instead of Tk Unlock dialog.")
    args = parser.parse_args(argv)

    try:
        tx_path, tx_auto = resolve_bench_transcript(args.bench_root, args.transcript)
        event_id, eid_auto = resolve_bench_event_id(
            args.bench_root,
            args.event_id,
            transcript_path=tx_path,
            required=bool(args.resolve_names),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if tx_auto:
        print(f"[auto-detected transcript: {tx_path}]")
    if eid_auto and event_id:
        print(f"[auto-detected event_id: {event_id}]")

    paths = ensure_bench_dirs(args.bench_root)
    parsed = parse_transcript_file(tx_path)
    truth_data = load_ground_truth(args.truth)
    vid_name = args.video_name or parsed["header"].get("clip") or os.path.splitext(os.path.basename(tx_path))[0]

    vault = None
    storage = None
    alias_to_name = None
    if args.resolve_names or args.vault_dir or args.unknown_cluster_json:
        vault, storage = unlock_vault_through_app(vault_dir=args.vault_dir, use_gui=not args.no_gui)
        if args.resolve_names and event_id:
            alias_to_name = EventRosterManager(storage).get_alias_to_name_map(event_id)

    try:
        report = score_segments_against_truth(
            pred_turns=parsed["turns"],
            truth_data=truth_data,
            video_name=vid_name,
            storage=storage,
            alias_to_name=alias_to_name,
            holdout_mode=args.holdout_mode,
        )
        if args.unknown_cluster_json and args.unknown_excluded_spk and storage is not None:
            roster_items = EventRosterManager(storage).load_event_roster(event_id) if event_id else None
            report["unknown_speaker_test"] = run_unknown_speaker_test(
                args.unknown_cluster_json,
                storage=storage,
                excluded_spk_id=args.unknown_excluded_spk,
                roster_items=roster_items,
            )

        md_text = format_score_report_markdown(report)
        print(md_text)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        stem = os.path.splitext(os.path.basename(tx_path))[0]
        md_out = os.path.join(paths["reports"], f"score_{stem}_{stamp}.md")
        json_out = os.path.join(paths["reports"], f"score_{stem}_{stamp}.json")
        with open(md_out, "w", encoding="utf-8") as fh:
            fh.write(md_text)
        with open(json_out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
        print(f"Saved local report: {md_out}")
        print(f"Saved local JSON  : {json_out}")
    finally:
        if vault is not None:
            vault.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
