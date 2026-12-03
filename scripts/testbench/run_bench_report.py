"""
scripts/testbench/run_bench_report.py

Wrapper that discovers every panel transcript + matching ground truth
(.xlsx/.csv filled label sheet or .truth.json) under D:\\Events\\Dev_Bench\\,
scores every panel, and writes one combined summary table into reports\\.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scribe_core.event_roster_manager import EventRosterManager
from scribe_core.vault_v2 import VaultV2StorageEngine
from scripts.testbench.common import (
    DEFAULT_BENCH_ROOT,
    discover_bench_transcripts,
    ensure_bench_dirs,
    infer_event_id_for_transcript,
    parse_transcript_file,
    read_label_sheet,
    sanitize_bench_root,
    unlock_vault_through_app,
)
from scripts.testbench.score_run import load_ground_truth, score_segments_against_truth


def _sheet_has_labels(path: str) -> bool:
    try:
        rows = read_label_sheet(path)
        return any(str(r.get("true_speaker", "") or "").strip() for r in rows)
    except Exception:
        return False


def _find_truth_for_transcript(bench_root: str, transcript_path: str) -> Optional[str]:
    """
    Matches a panel transcript stem to its ground truth under bench_root:
    prefers filled <stem>_label_sheet.xlsx/.csv, then <stem>.truth.json.
    """
    root = sanitize_bench_root(bench_root)
    stem = os.path.splitext(os.path.basename(transcript_path))[0]
    tx_dir = os.path.dirname(os.path.abspath(transcript_path))
    event_root = (
        os.path.dirname(os.path.dirname(tx_dir))
        if os.path.basename(tx_dir).lower() == "transcripts"
        else root
    )

    search_dirs = []
    for d in (
        os.path.join(root, "truth"),
        os.path.join(root, "panel"),
        os.path.join(event_root, "truth"),
        os.path.join(event_root, "panel"),
        tx_dir,
    ):
        abs_d = os.path.abspath(d)
        if abs_d not in search_dirs and os.path.isdir(abs_d):
            search_dirs.append(abs_d)

    for sdir in search_dirs:
        for ext in (".xlsx", ".csv"):
            cand = os.path.join(sdir, f"{stem}_label_sheet{ext}")
            if os.path.isfile(cand) and _sheet_has_labels(cand):
                return cand

    for sdir in search_dirs:
        cand = os.path.join(sdir, f"{stem}.truth.json")
        if os.path.isfile(cand):
            return cand

    return None


def discover_panel_pairs(bench_root: str) -> Dict[str, Any]:
    """
    Returns {"matched": [...], "skipped": [...]} for transcripts under bench_root.
    """
    transcripts = discover_bench_transcripts(bench_root)
    matched: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []

    for tx in transcripts:
        truth = _find_truth_for_transcript(bench_root, tx)
        if not truth:
            skipped.append({
                "transcript": tx,
                "reason": "No filled label sheet (<stem>_label_sheet.xlsx/.csv) or <stem>.truth.json found.",
            })
            continue
        matched.append({
            "transcript": tx,
            "truth": truth,
            "event_id": infer_event_id_for_transcript(tx),
            "video_name": os.path.splitext(os.path.basename(tx))[0],
        })

    return {"matched": matched, "skipped": skipped}


def format_bench_summary_markdown(batch_report: Dict[str, Any]) -> str:
    lines: List[str] = [
        f"# Voice ID Test Bench Summary — {batch_report['bench_root']}",
        "",
        "| Video | Real speakers | Detected | Lines checked | Correct | Wrong | Unidentified | Audience | Time (s) | Correct (s) | Wrong (s) | Unidentified (s) | Audience (s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in batch_report["panels"]:
        s = r["summary"]
        lines.append(
            f"| {s['Video']} | {s['Real speakers']} | {s['Detected']} | "
            f"{s['Lines checked']} | {s['Correct']} | {s['Wrong']} | {s['Unidentified']} | {s['Audience']} | "
            f"{s['Time checked (s)']:.2f} | {s['Correct (s)']:.2f} | {s['Wrong (s)']:.2f} | "
            f"{s['Unidentified (s)']:.2f} | {s['Audience (s)']:.2f} |"
        )

    tot = batch_report["totals"]
    lines.append(
        f"| **TOTAL ({len(batch_report['panels'])})** | **-** | **-** | "
        f"**{tot['Lines checked']}** | **{tot['Correct']}** | **{tot['Wrong']}** | **{tot['Unidentified']}** | **{tot['Audience']}** | "
        f"**{tot['Time checked (s)']:.2f}** | **{tot['Correct (s)']:.2f}** | **{tot['Wrong (s)']:.2f}** | "
        f"**{tot['Unidentified (s)']:.2f}** | **{tot['Audience (s)']:.2f}** |"
    )

    if batch_report.get("skipped"):
        lines.extend(["", "## Skipped Transcripts (Missing / Blank Ground Truth)"])
        for sk in batch_report["skipped"]:
            lines.append(f"- `{os.path.basename(sk['transcript'])}`: {sk['reason']}")

    return "\n".join(lines) + "\n"


def run_bench_report(
    bench_root: str = DEFAULT_BENCH_ROOT,
    holdout_mode: str = "exclude",
    storage: Optional[VaultV2StorageEngine] = None,
    event_id_override: Optional[str] = None,
    resolve_names: bool = False,
) -> Dict[str, Any]:
    """
    Scores every matched panel transcript in bench_root and aggregates one summary table.
    """
    disc = discover_panel_pairs(bench_root)
    matched = disc["matched"]
    skipped = disc["skipped"]

    if not matched:
        detail = "; ".join(f"{os.path.basename(s['transcript'])}: {s['reason']}" for s in skipped)
        raise ValueError(
            f"No scorable panel transcript + ground truth pairs found under '{sanitize_bench_root(bench_root)}'."
            + (f" ({detail})" if detail else "")
        )

    alias_cache: Dict[str, Dict[str, str]] = {}
    roster_mgr = EventRosterManager(storage) if (storage is not None and resolve_names) else None

    panels: List[Dict[str, Any]] = []
    totals = {
        "Lines checked": 0,
        "Correct": 0,
        "Wrong": 0,
        "Unidentified": 0,
        "Audience": 0,
        "Time checked (s)": 0.0,
        "Correct (s)": 0.0,
        "Wrong (s)": 0.0,
        "Unidentified (s)": 0.0,
        "Audience (s)": 0.0,
    }

    for item in matched:
        parsed = parse_transcript_file(item["transcript"])
        truth_data = load_ground_truth(item["truth"])
        vid_name = parsed["header"].get("clip") or item["video_name"]
        eid = event_id_override or item.get("event_id")

        alias_to_name = None
        if roster_mgr is not None and eid:
            if eid not in alias_cache:
                alias_cache[eid] = roster_mgr.get_alias_to_name_map(eid)
            alias_to_name = alias_cache[eid]

        rep = score_segments_against_truth(
            pred_turns=parsed["turns"],
            truth_data=truth_data,
            video_name=vid_name,
            storage=storage,
            alias_to_name=alias_to_name,
            holdout_mode=holdout_mode,
        )
        rep["transcript_path"] = item["transcript"]
        rep["truth_path"] = item["truth"]
        panels.append(rep)

        s = rep["summary"]
        for k in ("Lines checked", "Correct", "Wrong", "Unidentified", "Audience"):
            totals[k] += int(s[k])
        for k in ("Time checked (s)", "Correct (s)", "Wrong (s)", "Unidentified (s)", "Audience (s)"):
            totals[k] = round(totals[k] + float(s[k]), 3)

    return {
        "bench_root": sanitize_bench_root(bench_root),
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "holdout_mode": holdout_mode,
        "panels": panels,
        "totals": totals,
        "skipped": skipped,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Score every panel transcript in D:\\Events\\Dev_Bench\\ and write one combined summary table."
    )
    parser.add_argument("--bench-root", default=DEFAULT_BENCH_ROOT)
    parser.add_argument("--holdout-mode", choices=("exclude", "flag"), default="exclude")
    parser.add_argument("--vault-dir", default=None)
    parser.add_argument("--event-id", default=None, help="Optional event_id override (otherwise read per panel manifest.json).")
    parser.add_argument("--resolve-names", action="store_true", help="Resolve aliases to real names inside local Dev_Bench\\reports\\ only.")
    parser.add_argument("--check-vault", action="store_true", help="Unlock Voice Vault for Zone 2 hold-out check.")
    parser.add_argument("--no-gui", action="store_true", help="Terminal passphrase prompt instead of Tk Unlock dialog.")
    parser.add_argument("--out", default=None, help="Optional output Markdown report path (defaults under <bench_root>\\reports\\).")
    args = parser.parse_args(argv)

    paths = ensure_bench_dirs(args.bench_root)
    vault = None
    storage = None
    if args.resolve_names or args.check_vault or args.vault_dir:
        vault, storage = unlock_vault_through_app(vault_dir=args.vault_dir, use_gui=not args.no_gui)

    try:
        try:
            batch_report = run_bench_report(
                bench_root=args.bench_root,
                holdout_mode=args.holdout_mode,
                storage=storage,
                event_id_override=args.event_id,
                resolve_names=args.resolve_names,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        md_text = format_bench_summary_markdown(batch_report)
        print(md_text)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        md_out = os.path.abspath(args.out) if args.out else os.path.join(paths["reports"], f"bench_summary_{stamp}.md")
        json_out = os.path.splitext(md_out)[0] + ".json"
        os.makedirs(os.path.dirname(md_out), exist_ok=True)
        with open(md_out, "w", encoding="utf-8") as fh:
            fh.write(md_text)
        with open(json_out, "w", encoding="utf-8") as fh:
            json.dump(batch_report, fh, indent=2)
        print(f"Saved bench summary: {md_out}")
        print(f"Saved bench JSON   : {json_out}")
    finally:
        if vault is not None:
            vault.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
