"""
scripts/testbench/holdout.py

Hold-out guard for Session Scribe voice identification test bench:
- Reads sample source file + time-range metadata stored strictly inside Vault v2 Biometric Zone (Zone 2).
- Never touches personal names (operates on anonymous spk_ IDs only).
- Detects when any test or synthetic turn overlaps an enrolled training sample range
  (by path, basename, or file hash), and either excludes or flags it during scoring.
- Provides a CLI/helper to backfill missing sample_sources metadata on older enrolled profiles.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scribe_core.vault_v2 import VaultV2StorageEngine
from scripts.testbench.common import sha256_file, unlock_vault_through_app


def intervals_overlap(a_start: float, a_end: float, b_start: float, b_end: float, eps: float = 1e-6) -> bool:
    """True when [a_start, a_end) and [b_start, b_end) have strictly positive overlap."""
    lo = max(float(a_start), float(b_start))
    hi = min(float(a_end), float(b_end))
    return (hi - lo) > eps


def _norm_path(p: Optional[str]) -> str:
    if not p:
        return ""
    return os.path.normcase(os.path.abspath(p))


def _same_media(
    cand_file: str,
    enrol_entry: Dict[str, Any],
    cand_sha256: Optional[str] = None,
) -> bool:
    enrol_file = enrol_entry.get("source_file", "") or ""
    enrol_name = enrol_entry.get("source_name", "") or (os.path.basename(enrol_file) if enrol_file else "")
    enrol_hash = enrol_entry.get("source_sha256", "")

    if cand_sha256 and enrol_hash and cand_sha256 == enrol_hash:
        return True
    if cand_file and enrol_file and _norm_path(cand_file) == _norm_path(enrol_file):
        return True
    cand_base = os.path.basename(cand_file).lower() if cand_file else ""
    if cand_base and enrol_name and cand_base == enrol_name.lower():
        return True
    return False


def get_enrolled_holdout_info(
    storage: VaultV2StorageEngine,
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[str]]:
    """
    Reads hold-out sample metadata from Vault v2 Biometric Zone (Zone 2).
    Returns:
      - ranges_by_spk: {spk_id: [{"sample_name", "source_file", "source_name", "time_range", ...}, ...]}
      - missing_metadata_spks: list of active spk_ids lacking sample_sources metadata.
    """
    bio_ids = storage.list_biometric_ids(include_quarantined=False)
    ranges_by_spk: Dict[str, List[Dict[str, Any]]] = {}
    missing_meta: List[str] = []

    for spk_id in bio_ids:
        try:
            meta, _ = storage.read_biometric_record(spk_id)
        except Exception:
            continue
        if meta.get("quarantine", {}).get("is_quarantined", False):
            continue
        sources = meta.get("sample_sources", [])
        if not sources:
            missing_meta.append(spk_id)
            ranges_by_spk[spk_id] = []
        else:
            ranges_by_spk[spk_id] = list(sources)
    return ranges_by_spk, missing_meta


def add_missing_sample_metadata(
    storage: VaultV2StorageEngine,
    spk_id: str,
    sample_sources: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Stores source_file + time_range sample_sources metadata into Zone 2 for an existing profile.
    """
    normalized: List[Dict[str, Any]] = []
    for idx, entry in enumerate(sample_sources, start=1):
        src = str(entry.get("source_file", "") or "").strip()
        tr = entry.get("time_range") or [0.0, 0.0]
        item: Dict[str, Any] = {
            "sample_name": entry.get("sample_name") or f"sample_{idx}",
            "source_file": os.path.abspath(src) if src else "",
            "source_name": entry.get("source_name") or (os.path.basename(src) if src else ""),
            "time_range": [round(float(tr[0]), 3), round(float(tr[1]), 3)],
        }
        if entry.get("source_sha256"):
            item["source_sha256"] = str(entry["source_sha256"])
        elif src and os.path.isfile(src):
            item["source_sha256"] = sha256_file(src)
        normalized.append(item)
    return storage.set_sample_sources(spk_id, normalized)


def find_holdout_overlaps(
    source_file: str,
    start_sec: float,
    end_sec: float,
    enrolled_ranges: Dict[str, List[Dict[str, Any]]],
    source_sha256: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Returns list of overlapping enrolment sample metadata dicts for a candidate audio slice."""
    overlaps: List[Dict[str, Any]] = []
    for spk_id, entries in enrolled_ranges.items():
        for ent in entries:
            if not _same_media(source_file, ent, cand_sha256=source_sha256):
                continue
            tr = ent.get("time_range")
            if not tr or len(tr) < 2:
                continue
            if intervals_overlap(start_sec, end_sec, float(tr[0]), float(tr[1])):
                overlaps.append({
                    "spk_id": spk_id,
                    "sample_name": ent.get("sample_name", ""),
                    "source_file": ent.get("source_file", ""),
                    "enrol_range": [float(tr[0]), float(tr[1])],
                    "test_range": [float(start_sec), float(end_sec)],
                })
    return overlaps


def compute_held_out_intervals(
    total_duration_sec: float,
    used_ranges: Sequence[Tuple[float, float]],
    min_duration_sec: float = 2.0,
) -> List[Tuple[float, float]]:
    """
    Returns non-overlapping sub-intervals of [0, total_duration_sec] after subtracting used_ranges.
    """
    total = max(0.0, float(total_duration_sec))
    if total <= 0.0:
        return []
    merged: List[Tuple[float, float]] = []
    for s, e in sorted((max(0.0, float(a)), min(total, float(b))) for a, b in used_ranges if b > a):
        if merged and s <= merged[-1][1] + 1e-6:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))

    free: List[Tuple[float, float]] = []
    cur = 0.0
    for s, e in merged:
        if s - cur >= min_duration_sec:
            free.append((round(cur, 3), round(s, 3)))
        cur = max(cur, e)
    if total - cur >= min_duration_sec:
        free.append((round(cur, 3), round(total, 3)))
    return free


def filter_turns_against_holdout(
    turns: Sequence[Dict[str, Any]],
    enrolled_ranges: Dict[str, List[Dict[str, Any]]],
    default_source_file: Optional[str] = None,
    source_hashes: Optional[Dict[str, str]] = None,
    mode: str = "exclude",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """
    Checks truth/test turns against Zone 2 enrolment ranges.
    Returns (kept_turns, flagged_overlaps, warnings).
    Each turn can optionally supply:
      - source_file + source_start + source_end (synthetic panel provenance), OR
      - multiple component sources in 'sources': [{source_file, source_start, source_end}, ...] (overlap turns), OR
      - fall back to default_source_file with turn['start'], turn['end'].
    """
    kept: List[Dict[str, Any]] = []
    flagged: List[Dict[str, Any]] = []
    warnings: List[str] = []
    hashes = source_hashes or {}

    for t in turns:
        checks: List[Tuple[str, float, float]] = []
        if isinstance(t.get("sources"), list) and t["sources"]:
            for comp in t["sources"]:
                sf_path = comp.get("source_file") or default_source_file or ""
                checks.append((
                    sf_path,
                    float(comp.get("source_start", t.get("start", 0.0))),
                    float(comp.get("source_end", t.get("end", 0.0))),
                ))
        elif t.get("source_file"):
            checks.append((
                str(t["source_file"]),
                float(t.get("source_start", t.get("start", 0.0))),
                float(t.get("source_end", t.get("end", 0.0))),
            ))
        elif default_source_file:
            checks.append((
                default_source_file,
                float(t.get("start", 0.0)),
                float(t.get("end", 0.0)),
            ))

        turn_overlaps: List[Dict[str, Any]] = []
        for sf_path, s_t, e_t in checks:
            c_hash = hashes.get(_norm_path(sf_path))
            turn_overlaps.extend(find_holdout_overlaps(sf_path, s_t, e_t, enrolled_ranges, source_sha256=c_hash))

        item = dict(t)
        if turn_overlaps:
            item["holdout_overlap"] = True
            item["holdout_matches"] = turn_overlaps
            flagged.append(item)
            if mode == "flag":
                kept.append(item)
        else:
            item["holdout_overlap"] = False
            kept.append(item)

    missing_spks = [spk for spk, srcs in enrolled_ranges.items() if not srcs]
    if missing_spks:
        warnings.append(
            f"{len(missing_spks)} enrolled profile(s) lack sample_sources hold-out metadata; "
            "run scripts.testbench.holdout --backfill to record source file and time ranges."
        )
    return kept, flagged, warnings


def _parse_range_arg(spec: str) -> Tuple[str, float, float]:
    """Parses '<source_file>@<start>:<end>' into (source_file, start_sec, end_sec)."""
    if "@" not in spec or ":" not in spec.rsplit("@", 1)[1]:
        raise ValueError(f"Expected '<source_file>@<start>:<end>', got {spec!r}")
    src, rng = spec.rsplit("@", 1)
    s_str, e_str = rng.split(":", 1)
    s_val, e_val = float(s_str), float(e_str)
    if e_val <= s_val:
        raise ValueError(f"Invalid range {s_val}..{e_val} in {spec!r}")
    return src, s_val, e_val


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or backfill Voice Vault Zone 2 hold-out sample metadata.")
    parser.add_argument("--vault-dir", default=None, help="Optional custom vault directory.")
    parser.add_argument("--no-gui", action="store_true", help="Prompt in terminal instead of Tk Unlock dialog.")
    parser.add_argument("--check", action="store_true", help="Check profiles for missing sample_sources metadata.")
    parser.add_argument("--backfill", action="store_true", help="Attach sample_sources metadata to an existing profile.")
    parser.add_argument("--spk-id", default=None, help="Target profile spk_ ID for --backfill.")
    parser.add_argument(
        "--sample",
        action="append",
        default=[],
        help="Sample source specification '<source_file>@<start>:<end>' (repeatable).",
    )
    args = parser.parse_args(argv)

    vault, storage = unlock_vault_through_app(vault_dir=args.vault_dir, use_gui=not args.no_gui)
    try:
        ranges_by_spk, missing = get_enrolled_holdout_info(storage)
        print(f"Active profiles inspected: {len(ranges_by_spk)}")
        print(f"Missing hold-out metadata: {len(missing)} profile(s) -> {missing}")
        for spk_id, entries in sorted(ranges_by_spk.items()):
            print(f"  {spk_id}: {len(entries)} sample source record(s)")

        if args.backfill:
            if not args.spk_id or not args.sample:
                raise SystemExit("--backfill requires --spk-id and at least one --sample '<path>@<start>:<end>'.")
            sources = []
            for idx, spec in enumerate(args.sample, start=1):
                src, s_val, e_val = _parse_range_arg(spec)
                sources.append({
                    "sample_name": f"sample_{idx}",
                    "source_file": os.path.abspath(src),
                    "source_name": os.path.basename(src),
                    "time_range": [s_val, e_val],
                })
            updated = add_missing_sample_metadata(storage, args.spk_id, sources)
            print(f"Updated Zone 2 hold-out metadata for {args.spk_id}: {len(updated.get('sample_sources', []))} sample(s).")
    finally:
        vault.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
