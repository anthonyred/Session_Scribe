"""
scripts/testbench/sweep_thresholds.py

Re-runs closed-set voice identification directly from persisted cluster data
(scribe\\state\\clusters\\<clip>.json) across a grid of link, match, and margin
thresholds WITHOUT re-transcribing and WITHOUT changing any app threshold.
Reports correct, wrong, and unidentified counts (lines & speaking time).
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence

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
    resolve_bench_clusters_dir,
    resolve_bench_event_id,
    unlock_vault_through_app,
)
from scripts.testbench.score_run import load_ground_truth, score_segments_against_truth


def load_cluster_json_bundle(clusters_dir_or_file: str) -> List[Dict[str, Any]]:
    """Loads persisted cluster JSON dicts from a directory or single file."""
    files: List[str] = []
    if os.path.isfile(clusters_dir_or_file):
        files = [clusters_dir_or_file]
    elif os.path.isdir(clusters_dir_or_file):
        files = [
            os.path.join(clusters_dir_or_file, f)
            for f in sorted(os.listdir(clusters_dir_or_file))
            if f.endswith(".json")
        ]
    out: List[Dict[str, Any]] = []
    for fp in files:
        with open(fp, "r", encoding="utf-8") as fh:
            out.append(json.load(fh))
    return out


def sweep_thresholds(
    cluster_jsons: Sequence[Dict[str, Any]],
    truth_data: Dict[str, Any],
    storage: VaultV2StorageEngine,
    roster_items: List[Dict[str, Any]],
    link_values: Sequence[float] = (0.65, 0.70, 0.75),
    match_values: Sequence[float] = (0.55, 0.60, 0.65, 0.70),
    margin_values: Sequence[float] = (0.04, 0.08, 0.12),
    is_solo: bool = False,
    holdout_mode: str = "exclude",
) -> List[Dict[str, Any]]:
    """
    Re-evaluates identification over all (link, match, margin) combinations in memory
    using IdentificationEngine without re-transcribing or persisting changes.
    """
    q_mgr = QuarantineManager(storage)
    results: List[Dict[str, Any]] = []

    for link_t in link_values:
        for match_t in match_values:
            for margin_t in margin_values:
                cfg = IdentificationConfig(
                    cross_clip_link_threshold=float(link_t),
                    match_threshold=float(match_t),
                    second_best_margin=float(margin_t),
                )
                engine = IdentificationEngine(
                    vault_storage=storage,
                    quarantine_mgr=q_mgr,
                    config=cfg,
                )

                # Build fresh SpeakerCluster dicts per clip and preserve segment->(clip, cluster_id) lookup
                clip_cluster_dicts: List[Dict[str, SpeakerCluster]] = []
                # Track original (clip_name, orig_cluster_id) -> cluster object
                orig_cluster_refs: Dict[tuple, SpeakerCluster] = {}
                for cdata in cluster_jsons:
                    cname = cdata.get("clip_name", "clip")
                    c_dict: Dict[str, SpeakerCluster] = {}
                    for cid, cinfo in cdata.get("clusters", {}).items():
                        cent = cinfo.get("centroid", [])
                        cl = SpeakerCluster(
                            cluster_id=cid,
                            clip_names=[cname],
                            turn_intervals=[tuple(t) for t in cinfo.get("turn_intervals", [])],
                            centroid=np.array(cent, dtype=np.float32) if cent else None,
                            sample_count=int(cinfo.get("sample_count", len(cinfo.get("turn_intervals", [])))),
                            matched_alias="[Unidentified]",
                            is_unidentified=True,
                        )
                        c_dict[cid] = cl
                        orig_cluster_refs[(cname, cid)] = cl
                    if c_dict:
                        clip_cluster_dicts.append(c_dict)

                # Link across clips and track which linked cluster holds each original interval/centroid
                # Snapshot original centroids before in-place weighted centroid updates
                orig_centroids = {k: (v.centroid.copy() if v.centroid is not None else None) for k, v in orig_cluster_refs.items()}
                linked_clusters = engine.link_clusters_across_clips(clip_cluster_dicts)
                engine.match_roster(linked_clusters, roster_items, is_solo=is_solo)

                # Map each (clip_name, orig_cluster_id) to best matching linked cluster outcome
                # Note: link_clusters_across_clips mutates the representative cluster object kept in linked_clusters
                linked_by_clip_turn: Dict[tuple, SpeakerCluster] = {}
                for lc in linked_clusters:
                    for key, cl_obj in orig_cluster_refs.items():
                        if cl_obj is lc:
                            linked_by_clip_turn[key] = lc
                # For non-first merged clusters, resolve by highest similarity to linked_clusters if above link_t
                for key, cl_obj in orig_cluster_refs.items():
                    if key in linked_by_clip_turn:
                        continue
                    oc = orig_centroids.get(key)
                    if oc is None:
                        linked_by_clip_turn[key] = cl_obj
                        continue
                    best_lc = None
                    best_s = -1.0
                    for lc in linked_clusters:
                        if lc.centroid is not None and key[0] in lc.clip_names:
                            s = float(np.dot(oc, lc.centroid))
                            if s > best_s:
                                best_s = s
                                best_lc = lc
                    linked_by_clip_turn[key] = best_lc if best_lc is not None else cl_obj

                # Reconstruct predicted segments cleanly
                pred_turns: List[Dict[str, Any]] = []
                for cdata in cluster_jsons:
                    cname = cdata.get("clip_name", "clip")
                    for seg in cdata.get("segments", []):
                        cid = str(seg.get("cluster_id", ""))
                        cl = linked_by_clip_turn.get((cname, cid))
                        pred_lbl = cl.matched_alias if cl is not None else "[Unidentified]"
                        pred_turns.append({
                            "start": float(seg.get("start", 0.0)),
                            "end": float(seg.get("end", 0.0)),
                            "label": pred_lbl,
                            "is_overlapping": bool(seg.get("is_overlapping", False)),
                        })

                scored = score_segments_against_truth(
                    pred_turns=pred_turns,
                    truth_data=truth_data,
                    video_name="sweep",
                    storage=storage,
                    holdout_mode=holdout_mode,
                )
                s = scored["summary"]
                results.append({
                    "link": round(float(link_t), 4),
                    "match": round(float(match_t), 4),
                    "margin": round(float(margin_t), 4),
                    "lines_checked": s["Lines checked"],
                    "correct": s["Correct"],
                    "wrong": s["Wrong"],
                    "unidentified": s["Unidentified"],
                    "audience": s["Audience"],
                    "sec_checked": s["Time checked (s)"],
                    "sec_correct": s["Correct (s)"],
                    "sec_wrong": s["Wrong (s)"],
                    "sec_unidentified": s["Unidentified (s)"],
                })

    return results


def format_sweep_table(rows: Sequence[Dict[str, Any]]) -> str:
    lines = [
        "| Link | Match | Margin | Checked | Correct | Wrong | Unidentified | Time (s) | Correct (s) | Wrong (s) | Unidentified (s) |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            f"| {r['link']:.2f} | {r['match']:.2f} | {r['margin']:.2f} | "
            f"{r['lines_checked']} | {r['correct']} | {r['wrong']} | {r['unidentified']} | "
            f"{r['sec_checked']:.2f} | {r['sec_correct']:.2f} | {r['sec_wrong']:.2f} | {r['sec_unidentified']:.2f} |"
        )
    return "\n".join(lines) + "\n"


def _parse_float_grid(spec: str) -> List[float]:
    return [float(x.strip()) for x in spec.split(",") if x.strip()]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sweep link/match/margin thresholds on persisted cluster JSONs without re-transcribing.")
    parser.add_argument("--clusters", default=None, help="Path to scribe\\state\\clusters\\ folder or single <clip>.json (auto-detected if omitted).")
    parser.add_argument("--truth", required=True, help="Ground truth (.truth.json or filled .xlsx/.csv label sheet).")
    parser.add_argument("--event-id", default=None, help="Event ID for encrypted roster lookup (auto-detected from bench manifest.json if omitted).")
    parser.add_argument("--vault-dir", default=None)
    parser.add_argument("--bench-root", default=DEFAULT_BENCH_ROOT)
    parser.add_argument("--link-grid", default="0.65,0.70,0.75")
    parser.add_argument("--match-grid", default="0.55,0.60,0.65,0.70")
    parser.add_argument("--margin-grid", default="0.04,0.08,0.12")
    parser.add_argument("--solo", action="store_true")
    parser.add_argument("--holdout-mode", choices=("exclude", "flag"), default="exclude")
    parser.add_argument("--save-report", action="store_true", help="Also write report table into <bench_root>\\reports\\.")
    parser.add_argument("--no-gui", action="store_true")
    args = parser.parse_args(argv)

    try:
        clusters_path, c_auto = resolve_bench_clusters_dir(args.bench_root, args.clusters)
        event_id, eid_auto = resolve_bench_event_id(args.bench_root, args.event_id, required=True)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if c_auto:
        print(f"[auto-detected clusters: {clusters_path}]")
    if eid_auto and event_id:
        print(f"[auto-detected event_id: {event_id}]")

    cluster_jsons = load_cluster_json_bundle(clusters_path)
    if not cluster_jsons:
        raise SystemExit(f"No cluster JSON files found at {clusters_path}")
    truth_data = load_ground_truth(args.truth)

    vault, storage = unlock_vault_through_app(vault_dir=args.vault_dir, use_gui=not args.no_gui)
    try:
        roster_items = EventRosterManager(storage).load_event_roster(event_id)
        if not roster_items:
            raise SystemExit(f"No roster items found in vault for event_id={event_id}")

        rows = sweep_thresholds(
            cluster_jsons=cluster_jsons,
            truth_data=truth_data,
            storage=storage,
            roster_items=roster_items,
            link_values=_parse_float_grid(args.link_grid),
            match_values=_parse_float_grid(args.match_grid),
            margin_values=_parse_float_grid(args.margin_grid),
            is_solo=args.solo,
            holdout_mode=args.holdout_mode,
        )
        table = format_sweep_table(rows)
        print(table)
        if args.save_report:
            paths = ensure_bench_dirs(args.bench_root)
            out_md = os.path.join(paths["reports"], "threshold_sweep.md")
            with open(out_md, "w", encoding="utf-8") as fh:
                fh.write("# Voice Identification Threshold Sweep\n\n" + table)
            print(f"Saved sweep table: {out_md}")
    finally:
        vault.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
