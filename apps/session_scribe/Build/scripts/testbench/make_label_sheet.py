"""
scripts/testbench/make_label_sheet.py

For a real panel video transcript, picks ~40 random turns and writes a BLANK
Excel (.xlsx with roster DataValidation dropdown) and/or CSV label sheet:
  turn_id, start, end, duration_sec, text_snippet, true_speaker (BLANK), notes
Zero app guesses are included in the sheet so human labellers remain unbiased.
"""

from __future__ import annotations

import argparse
import os
import random
import sys
from typing import Any, Dict, List, Optional, Sequence

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scribe_core.event_roster_manager import EventRosterManager
from scripts.testbench.common import (
    DEFAULT_BENCH_ROOT,
    format_timestamp,
    parse_transcript_file,
    resolve_bench_event_id,
    resolve_bench_transcript,
    unlock_vault_through_app,
    write_label_csv,
    write_label_xlsx,
)


def make_label_sheet(
    transcript_path: str,
    output_path: str,
    roster_choices: Sequence[str] = (),
    count: int = 40,
    seed: int = 42,
    snippet_max_chars: int = 160,
    also_csv: bool = False,
) -> Dict[str, Any]:
    """
    Samples up to `count` random turns from transcript_path and writes a blank
    labelling sheet (.xlsx or .csv). True-speaker column is strictly empty.
    """
    parsed = parse_transcript_file(transcript_path)
    all_turns = parsed.get("turns", [])
    if not all_turns:
        raise ValueError(f"No speech turns found in transcript: {transcript_path}")

    rng = random.Random(seed)
    sample_n = min(max(1, int(count)), len(all_turns))
    chosen = rng.sample(all_turns, sample_n)
    chosen.sort(key=lambda t: (float(t["start"]), float(t["end"])))

    rows: List[Dict[str, Any]] = []
    for idx, t in enumerate(chosen, start=1):
        txt = str(t.get("text", "")).strip()
        if len(txt) > snippet_max_chars:
            txt = txt[: snippet_max_chars - 1].rstrip() + "…"
        rows.append({
            "turn_id": idx,
            "start": format_timestamp(t["start"]),
            "end": format_timestamp(t["end"]),
            "duration_sec": round(float(t["duration"]), 3),
            "text_snippet": txt,
            "true_speaker": "",
            "notes": "",
        })

    dropdown = []
    seen = set()
    for ch in list(roster_choices) + ["[Unknown]", "[Audience]", "[Overlapping]"]:
        c = str(ch).strip()
        if c and c not in seen:
            seen.add(c)
            dropdown.append(c)

    out_abs = os.path.abspath(output_path)
    ext = os.path.splitext(out_abs)[1].lower()
    written_files = []
    if ext == ".csv":
        write_label_csv(out_abs, rows)
        written_files.append(out_abs)
    else:
        if ext != ".xlsx":
            out_abs = out_abs + ".xlsx"
        write_label_xlsx(out_abs, rows, dropdown_choices=dropdown)
        written_files.append(out_abs)
        if also_csv:
            csv_path = os.path.splitext(out_abs)[0] + ".csv"
            write_label_csv(csv_path, rows)
            written_files.append(csv_path)

    return {
        "transcript": os.path.abspath(transcript_path),
        "total_turns_in_transcript": len(all_turns),
        "sampled_count": len(rows),
        "dropdown_choices": dropdown,
        "written_files": written_files,
        "rows": rows,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Create a blank blind human-labelling sheet (~40 turns) for a panel transcript.")
    parser.add_argument("--transcript", default=None, help="Path to panel transcript .txt file (auto-detected from bench root if omitted).")
    parser.add_argument("--bench-root", default=DEFAULT_BENCH_ROOT)
    parser.add_argument("--out", default=None, help="Output .xlsx or .csv path (defaults under <bench_root>\\truth\\).")
    parser.add_argument("--count", type=int, default=40, help="Number of random turns to sample (default: 40).")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--roster", action="append", default=[], help="Roster entry label/alias for dropdown (repeatable).")
    parser.add_argument("--event-id", default=None, help="Optional event_id (auto-detected from bench manifest.json if omitted).")
    parser.add_argument("--vault-dir", default=None, help="Optional custom vault dir.")
    parser.add_argument("--resolve-names", action="store_true", help="Include decrypted names from unlocked vault in dropdown choices.")
    parser.add_argument("--also-csv", action="store_true", help="Also emit sibling .csv beside .xlsx.")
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

    stem = os.path.splitext(os.path.basename(tx_path))[0]
    out_path = args.out or os.path.join(args.bench_root, "truth", f"{stem}_label_sheet.xlsx")
    roster_choices = list(args.roster)

    vault = None
    if event_id and (args.resolve_names or not roster_choices):
        vault, storage = unlock_vault_through_app(vault_dir=args.vault_dir, use_gui=not args.no_gui)
        try:
            roster_mgr = EventRosterManager(storage)
            loaded = roster_mgr.load_event_roster(event_id)
            for item in loaded:
                if args.resolve_names and item.get("name"):
                    roster_choices.append(item["name"])
                elif item.get("alias"):
                    roster_choices.append(item["alias"])
        finally:
            vault.close()

    res = make_label_sheet(
        transcript_path=tx_path,
        output_path=out_path,
        roster_choices=roster_choices,
        count=args.count,
        seed=args.seed,
        also_csv=args.also_csv,
    )
    print(f"Sampled {res['sampled_count']} / {res['total_turns_in_transcript']} turns (blank true_speaker column).")
    for wf in res["written_files"]:
        print(f"  Label sheet written: {wf}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
