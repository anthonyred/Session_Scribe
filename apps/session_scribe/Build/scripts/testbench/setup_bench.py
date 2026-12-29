"""
scripts/testbench/setup_bench.py

Initializes D:\\Events\\Dev_Bench\\ (or custom --bench-root) with solo/, panel/, truth/, reports/
subfolders by copying chosen video/audio files (NEVER moving) and verifying SHA-256 hashes.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.testbench.common import (
    DEFAULT_BENCH_ROOT,
    ensure_bench_dirs,
    get_media_duration_seconds,
    sha256_file,
)


def _copy_and_verify(src_path: str, dest_dir: str) -> Dict[str, Any]:
    if not os.path.isfile(src_path):
        raise FileNotFoundError(f"Source media file not found: {src_path}")
    src_abs = os.path.abspath(src_path)
    src_hash = sha256_file(src_abs)
    dst_name = os.path.basename(src_abs)
    dst_abs = os.path.join(dest_dir, dst_name)
    # Never overwrite silently with a different file; if identical hash already present, reuse
    if os.path.isfile(dst_abs):
        existing_hash = sha256_file(dst_abs)
        if existing_hash != src_hash:
            stem, ext = os.path.splitext(dst_name)
            dst_name = f"{stem}_{src_hash[:8]}{ext}"
            dst_abs = os.path.join(dest_dir, dst_name)

    if not os.path.isfile(dst_abs):
        shutil.copy2(src_abs, dst_abs)
    dst_hash = sha256_file(dst_abs)
    if dst_hash != src_hash:
        try:
            os.remove(dst_abs)
        except OSError:
            pass
        raise RuntimeError(f"Hash verification failed after copy: {src_abs} ({src_hash}) != {dst_abs} ({dst_hash})")

    dur: Optional[float] = None
    try:
        dur = round(get_media_duration_seconds(dst_abs), 3)
    except Exception:
        dur = None

    return {
        "filename": dst_name,
        "source_path": src_abs,
        "bench_path": dst_abs,
        "sha256": dst_hash,
        "size_bytes": os.path.getsize(dst_abs),
        "duration_sec": dur,
    }


def setup_bench(
    bench_root: str = DEFAULT_BENCH_ROOT,
    solo_files: Sequence[str] = (),
    panel_files: Sequence[str] = (),
) -> Dict[str, Any]:
    """
    Creates Dev_Bench folder structure and copies solo/panel clips with SHA-256 verification.
    Originals are never modified or moved.
    """
    paths = ensure_bench_dirs(bench_root)
    index_path = os.path.join(paths["root"], "bench_index.json")

    if os.path.isfile(index_path):
        try:
            with open(index_path, "r", encoding="utf-8") as fh:
                index = json.load(fh)
        except Exception:
            index = {}
    else:
        index = {}

    solo_entries: List[Dict[str, Any]] = list(index.get("solo", []))
    panel_entries: List[Dict[str, Any]] = list(index.get("panel", []))

    known_solo = {e.get("bench_path"): i for i, e in enumerate(solo_entries)}
    known_panel = {e.get("bench_path"): i for i, e in enumerate(panel_entries)}

    for src in solo_files:
        rec = _copy_and_verify(src, paths["solo"])
        if rec["bench_path"] in known_solo:
            solo_entries[known_solo[rec["bench_path"]]] = rec
        else:
            known_solo[rec["bench_path"]] = len(solo_entries)
            solo_entries.append(rec)

    for src in panel_files:
        rec = _copy_and_verify(src, paths["panel"])
        if rec["bench_path"] in known_panel:
            panel_entries[known_panel[rec["bench_path"]]] = rec
        else:
            known_panel[rec["bench_path"]] = len(panel_entries)
            panel_entries.append(rec)

    index.update({
        "bench_root": paths["root"],
        "updated_utc": datetime.now(timezone.utc).isoformat(),
        "solo": solo_entries,
        "panel": panel_entries,
    })

    tmp = index_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(index, fh, indent=2)
    os.replace(tmp, index_path)
    return index


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Set up Session Scribe voice ID test bench (copy + SHA-256 verify).")
    parser.add_argument("--bench-root", default=DEFAULT_BENCH_ROOT, help=f"Bench folder (default: {DEFAULT_BENCH_ROOT}).")
    parser.add_argument("--solo", action="append", default=[], help="Solo video/audio file to copy into solo/ (repeatable).")
    parser.add_argument("--panel", action="append", default=[], help="Panel video/audio file to copy into panel/ (repeatable).")
    args = parser.parse_args(argv)

    idx = setup_bench(bench_root=args.bench_root, solo_files=args.solo, panel_files=args.panel)
    print(f"Test bench ready at: {idx['bench_root']}")
    print(f"  solo/ clips : {len(idx['solo'])}")
    print(f"  panel/ clips: {len(idx['panel'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
