"""
scripts/diagnose_manifest.py

Strictly READ-ONLY diagnostic for Session Scribe event manifests.
Prints ONLY:
  - manifest path (actual vs expected)
  - compared field names
  - manifest value vs expected value for paths and IDs (NO speaker names)
  - EQUAL / DIFFERENT verdicts

Never writes, modifies, creates, or deletes any file.
"""

from __future__ import annotations

import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BUILD_ROOT = os.path.dirname(SCRIPT_DIR)
if BUILD_ROOT not in sys.path:
    sys.path.insert(0, BUILD_ROOT)

from scribe_core.event_paths import (
    expected_manifest_path,
    get_manifest_event_id,
    get_manifest_uuid,
    normalize_path,
    parse_event_date,
    same_path,
)


def _verdict(equal: bool) -> str:
    return "EQUAL" if equal else "DIFFERENT"


def diagnose(event_root: str) -> int:
    selected_root = os.path.abspath(event_root.strip().strip('"'))
    exp_manifest = expected_manifest_path(selected_root)
    actual_manifest = exp_manifest

    print("=== Session Scribe Manifest Diagnostic (READ-ONLY) ===")
    print(f"manifest_path: {actual_manifest}")
    print(f"manifest_exists: {os.path.isfile(actual_manifest)}")
    if not os.path.isfile(actual_manifest):
        print("status: NO_MANIFEST")
        return 1

    try:
        with open(actual_manifest, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        print(f"status: UNREADABLE ({type(exc).__name__}: {exc})")
        return 2

    stored_root = str(data.get("event_root") or "")
    manifest_uuid = get_manifest_uuid(data)
    event_id = get_manifest_event_id(data)
    ev = data.get("event") if isinstance(data.get("event"), dict) else {}
    raw_date = str(ev.get("date") or "")

    print("\n--- Path Comparisons ---")
    print(f"field: manifest_path")
    print(f"  manifest_value:   {actual_manifest}")
    print(f"  expected_value:   {exp_manifest}")
    print(f"  result:           {_verdict(same_path(actual_manifest, exp_manifest))}")

    print(f"field: event_root (raw)")
    print(f"  manifest_value:   {stored_root or '(missing)'}")
    print(f"  expected_value:   {selected_root}")
    print(f"  result:           {_verdict(stored_root == selected_root) if stored_root else 'MISSING (no event_root stored)'}")

    norm_stored = normalize_path(stored_root) if stored_root else ""
    norm_selected = normalize_path(selected_root)
    print(f"field: event_root (normalized)")
    print(f"  manifest_value:   {norm_stored or '(missing)'}")
    print(f"  expected_value:   {norm_selected}")
    print(f"  result:           {_verdict(norm_stored == norm_selected) if stored_root else 'MISSING (no event_root stored)'}")

    if stored_root:
        print(f"stored_event_root_exists_on_disk: {os.path.isdir(stored_root)}")
        stored_manifest = expected_manifest_path(stored_root)
        print(f"stored_event_root_has_manifest:   {os.path.isfile(stored_manifest)}")

    print("\n--- Identity Fields (IDs only, no speaker names) ---")
    print(f"field: manifest_uuid")
    print(f"  manifest_value:   {manifest_uuid or '(missing - legacy manifest)'}")
    print(f"field: event.event_id")
    print(f"  manifest_value:   {event_id or '(missing)'}")

    print("\n--- Date Parseability Check (does not affect identity) ---")
    print(f"field: event.date")
    print(f"  present:          {bool(raw_date.strip())}")
    print(f"  parse_status:     {'PARSEABLE' if (raw_date.strip() and parse_event_date(raw_date) is not None) else 'UNPARSEABLE'}")

    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print('Usage: python scripts\\diagnose_manifest.py "<event_folder_path>"')
        return 2
    return diagnose(sys.argv[1])


if __name__ == "__main__":
    raise SystemExit(main())
