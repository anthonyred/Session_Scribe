"""
Canonical event-folder layout for Session Scribe.

The user selects an event root: D:\\Events\\<event>
Derived paths:
  <event>\\data
  <event>\\data\\Photos
  <event>\\data\\Videos
  <event>\\scribe
  <event>\\scribe\\manifest.json
  <event>\\scribe\\glossary.txt
  <event>\\scribe\\test
  <event>\\scribe\\transcripts
  <event>\\scribe\\work
  <event>\\scribe\\logs
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

LEAF_FOLDER_NAMES = frozenset({
    "data",
    "videos",
    "photos",
    "scribe",
    "work",
    "test",
    "transcripts",
    "logs",
    "combined",
    "reports",
})

GLOSSARY_FILENAME = "glossary.txt"


def _strip_extended_prefix(path: str) -> str:
    """Strip Windows extended-length prefixes (\\\\?\\ or \\\\?\\UNC\\)."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def normalize_path(path: str) -> str:
    if not path:
        return ""
    cleaned = _strip_extended_prefix(path.strip())
    norm = os.path.normcase(os.path.abspath(os.path.normpath(cleaned)))
    # Strip trailing separator unless it is a drive root like "c:\"
    if len(norm) > 3 and norm.endswith(os.sep):
        norm = norm.rstrip(os.sep)
    return norm


def same_path(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return normalize_path(a) == normalize_path(b)


def is_under_root(path: str, root: str) -> bool:
    """True if path is the root or a file/folder inside it (same drive)."""
    if not path or not root:
        return False
    try:
        npath = normalize_path(path)
        nroot = normalize_path(root)
    except (OSError, ValueError):
        return False
    if npath == nroot:
        return True
    prefix = nroot + os.sep
    return npath.startswith(prefix)


def proposed_event_root(selected: str) -> str:
    """Walk up from data/Videos/scribe/etc. to the event root."""
    if not selected:
        return selected
    p = os.path.abspath(selected)
    while os.path.basename(p).lower() in LEAF_FOLDER_NAMES:
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p


def derive_event_paths(event_root: str) -> Dict[str, str]:
    root = os.path.abspath(event_root.strip())
    data = os.path.join(root, "data")
    scribe = os.path.join(root, "scribe")
    return {
        "event_root": root,
        "data": data,
        "photos": os.path.join(data, "Photos"),
        "videos": os.path.join(data, "Videos"),
        "scribe": scribe,
        "manifest": os.path.join(scribe, "manifest.json"),
        "glossary": os.path.join(scribe, GLOSSARY_FILENAME),
        "test": os.path.join(scribe, "test"),
        "transcripts": os.path.join(scribe, "transcripts"),
        "work": os.path.join(scribe, "work"),
        "logs": os.path.join(scribe, "logs"),
        "transcription_log": os.path.join(scribe, "logs", "transcription.log"),
        # Per-clip state (replaces .meta.json sidecars beside transcripts).
        "state": os.path.join(scribe, "state"),
        "combined": os.path.join(scribe, "combined"),
        "reports": os.path.join(scribe, "reports"),
    }


def format_paths_banner(paths: Dict[str, str]) -> str:
    return (
        f"Event root: {paths['event_root']}\n"
        f"data: {paths['data']}\n"
        f"scribe: {paths['scribe']}\n"
        f"manifest: {paths['manifest']}"
    )


def format_paths_log_header(paths: Dict[str, str]) -> str:
    return "Resolved paths:\n" + format_paths_banner(paths)


def expected_manifest_path(event_root: str) -> str:
    return os.path.join(os.path.abspath(event_root), "scribe", "manifest.json")


_DATE_FORMATS = (
    "%d %B %Y",
    "%d %b %Y",
    "%B %d, %Y",
    "%b %d, %Y",
    "%B %d %Y",
    "%b %d %Y",
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%Y/%m/%d",
    "%m/%d/%Y",
)


def parse_event_date(date_str: str) -> Optional[datetime]:
    """Parse common human-entered event dates. Returns None if unparseable."""
    raw = (date_str or "").strip()
    if not raw:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def get_manifest_uuid(manifest: Optional[Dict[str, Any]]) -> str:
    """Extract the stable manifest UUID from a manifest dict."""
    if not isinstance(manifest, dict):
        return ""
    val = manifest.get("manifest_uuid") or manifest.get("uuid") or ""
    return str(val).strip()


def _atomic_write_json(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, path)


def backup_manifest_file(manifest_path: str) -> str:
    """Copy manifest.json to scribe\\manifest.bak.<timestamp>.json without overwriting."""
    scribe_dir = os.path.dirname(os.path.abspath(manifest_path))
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = os.path.join(scribe_dir, f"manifest.bak.{stamp}.json")
    counter = 1
    while os.path.exists(backup_path):
        backup_path = os.path.join(scribe_dir, f"manifest.bak.{stamp}_{counter}.json")
        counter += 1
    shutil.copy2(manifest_path, backup_path)
    return backup_path


def ensure_manifest_uuid(
    manifest_path: str,
    data: Dict[str, Any],
) -> Tuple[Dict[str, Any], bool, Optional[str]]:
    """
    Ensure a legacy manifest has a stable manifest_uuid.
    If missing, backs up the original manifest first and persists the UUID atomically.
    Returns (data, added, backup_path).
    """
    if get_manifest_uuid(data):
        return data, False, None
    backup_path = backup_manifest_file(manifest_path)
    updated = dict(data)
    updated["manifest_uuid"] = str(uuid.uuid4())
    _atomic_write_json(manifest_path, updated)
    return updated, True, backup_path


def inspect_manifest_event_match(
    manifest: Optional[Dict[str, Any]],
    manifest_path: str,
    event_root: str,
    expected_uuid: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Classify how *manifest* relates to *event_root*.

    Identity is determined by `manifest_uuid` (with `event_root` used only to detect
    moved/renamed folders vs copied manifests from another still-existing event).

    Returns dict with keys:
      - status: "match" | "moved" | "other_event" | "invalid"
      - stored_event_root: str
      - manifest_uuid: str
      - event_id: str
      - event_name: str
      - legacy_no_uuid: bool
      - path_matches: bool
      - reason: str
    """
    if not event_root or not manifest_path or not isinstance(manifest, dict):
        return {
            "status": "invalid",
            "stored_event_root": "",
            "manifest_uuid": "",
            "event_id": "",
            "event_name": "",
            "legacy_no_uuid": False,
            "path_matches": False,
            "reason": "Missing manifest or event folder path.",
        }

    stored_root = str(manifest.get("event_root") or "").strip()
    m_uuid = get_manifest_uuid(manifest)
    ev_id = get_manifest_event_id(manifest)
    ev_name = str((manifest.get("event") or {}).get("name") or "").strip()
    legacy_no_uuid = not bool(m_uuid)

    if not same_path(manifest_path, expected_manifest_path(event_root)):
        return {
            "status": "other_event",
            "stored_event_root": stored_root,
            "manifest_uuid": m_uuid,
            "event_id": ev_id,
            "event_name": ev_name,
            "legacy_no_uuid": legacy_no_uuid,
            "path_matches": False,
            "reason": "Manifest file is not located inside the selected event folder.",
        }

    # Explicit UUID conflict always means a different event.
    if expected_uuid and m_uuid and m_uuid != expected_uuid.strip():
        return {
            "status": "other_event",
            "stored_event_root": stored_root,
            "manifest_uuid": m_uuid,
            "event_id": ev_id,
            "event_name": ev_name,
            "legacy_no_uuid": legacy_no_uuid,
            "path_matches": same_path(stored_root, event_root) if stored_root else True,
            "reason": f"Manifest UUID belongs to another event ({ev_name or ev_id or 'unknown'}).",
        }

    if not stored_root or same_path(stored_root, event_root):
        return {
            "status": "match",
            "stored_event_root": stored_root,
            "manifest_uuid": m_uuid,
            "event_id": ev_id,
            "event_name": ev_name,
            "legacy_no_uuid": legacy_no_uuid,
            "path_matches": True,
            "reason": "",
        }

    # Path differs. Check if the original event folder still exists with the same manifest identity
    # (which indicates the manifest was COPIED from another event rather than the folder moved).
    if os.path.isdir(stored_root):
        other_manifest_path = expected_manifest_path(stored_root)
        if os.path.isfile(other_manifest_path):
            try:
                with open(other_manifest_path, "r", encoding="utf-8") as fh:
                    other_data = json.load(fh)
                other_uuid = get_manifest_uuid(other_data)
                other_ev_id = get_manifest_event_id(other_data)
                same_identity = bool(
                    (m_uuid and other_uuid and m_uuid == other_uuid)
                    or (ev_id and other_ev_id and ev_id == other_ev_id)
                )
                if same_identity:
                    return {
                        "status": "other_event",
                        "stored_event_root": stored_root,
                        "manifest_uuid": m_uuid,
                        "event_id": ev_id,
                        "event_name": ev_name,
                        "legacy_no_uuid": legacy_no_uuid,
                        "path_matches": False,
                        "reason": (
                            f"Manifest appears copied from existing event "
                            f"'{ev_name or os.path.basename(stored_root)}' at {stored_root}."
                        ),
                    }
            except Exception:
                pass

    return {
        "status": "moved",
        "stored_event_root": stored_root,
        "manifest_uuid": m_uuid,
        "event_id": ev_id,
        "event_name": ev_name,
        "legacy_no_uuid": legacy_no_uuid,
        "path_matches": False,
        "reason": f"Manifest points to previous folder: {stored_root}",
    }


def relink_manifest_to_folder(
    manifest_path: str,
    new_event_root: str,
) -> Tuple[Dict[str, Any], str]:
    """
    Back up manifest.json to scribe\\manifest.bak.<timestamp>.json, update event_root
    to *new_event_root*, ensure manifest_uuid exists, remap media paths if found under
    *new_event_root*, and save atomically.
    """
    with open(manifest_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    backup_path = backup_manifest_file(manifest_path)

    new_root = os.path.abspath(new_event_root.strip())
    data["event_root"] = new_root
    if not get_manifest_uuid(data):
        data["manifest_uuid"] = str(uuid.uuid4())

    for sess in data.get("sessions", []):
        for c in sess.get("clips", []):
            resolved = resolve_clip_media_path(c, new_root)
            if resolved:
                c["path"] = resolved
        for p in sess.get("photos", []):
            resolved = resolve_media_path_in_event(
                p.get("path", ""), p.get("name", ""), new_root, subfolder="Photos"
            )
            if resolved:
                p["path"] = resolved
    for p in data.get("unassigned_photos", []):
        resolved = resolve_media_path_in_event(
            p.get("path", ""), p.get("name", ""), new_root, subfolder="Photos"
        )
        if resolved:
            p["path"] = resolved

    _atomic_write_json(manifest_path, data)
    return data, backup_path


def archive_and_clear_manifest(manifest_path: str) -> str:
    """Back up a conflicting manifest.json and move it out of the way (never silently overwrite)."""
    backup_path = backup_manifest_file(manifest_path)
    os.remove(manifest_path)
    return backup_path


def manifest_belongs_to_event(
    manifest: Optional[Dict[str, Any]],
    manifest_path: str,
    event_root: str,
) -> bool:
    """
    Backwards-compatible check: True only if manifest matches *event_root* with no unresolved path mismatch.
    """
    return inspect_manifest_event_match(manifest, manifest_path, event_root)["status"] == "match"


def get_manifest_event_id(manifest: Optional[Dict[str, Any]]) -> str:
    """Extract event_id from either top-level manifest or nested manifest['event']."""
    if not isinstance(manifest, dict):
        return ""
    eid = manifest.get("event_id") or (manifest.get("event") or {}).get("event_id") or ""
    return str(eid).strip()


def resolve_media_path_in_event(
    recorded_path: str,
    filename: str,
    event_root: str,
    subfolder: str = "Videos",
) -> Optional[str]:
    """
    Resolve an event media file cleanly when files were moved between data/ and
    data/Videos (or data/Photos) after detection.
    Never resolves outside *event_root*. Returns None if no existing file is found.
    """
    if not event_root:
        return recorded_path if (recorded_path and os.path.isfile(recorded_path)) else None

    fname = filename or (os.path.basename(recorded_path) if recorded_path else "")
    candidates: List[str] = []
    if recorded_path:
        candidates.append(recorded_path)
    if fname:
        candidates.extend([
            os.path.join(event_root, "data", subfolder, fname),
            os.path.join(event_root, subfolder, fname),
            os.path.join(event_root, "data", fname),
            os.path.join(event_root, fname),
        ])

    seen = set()
    for cand in candidates:
        if not cand:
            continue
        norm = normalize_path(cand)
        if norm in seen:
            continue
        seen.add(norm)
        if is_under_root(cand, event_root) and os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def resolve_clip_media_path(
    clip_or_path: Any,
    event_root: str,
    clip_name: str = "",
) -> Optional[str]:
    """Resolve a clip dict or path string to an existing media file under *event_root*."""
    if isinstance(clip_or_path, dict):
        rec_path = clip_or_path.get("path") or ""
        fname = clip_name or clip_or_path.get("name") or clip_or_path.get("filename") or ""
    else:
        rec_path = str(clip_or_path or "")
        fname = clip_name or (os.path.basename(rec_path) if rec_path else "")
    return resolve_media_path_in_event(rec_path, fname, event_root, subfolder="Videos")


def validate_clips_for_event(clips: List[Dict[str, Any]], event_root: str) -> List[str]:
    errors: List[str] = []
    for clip in clips:
        name = clip.get("name") or "(unnamed clip)"
        path = clip.get("path") or ""
        if not path:
            errors.append(f"Clip '{name}' has no path in the manifest.")
            continue
        if not is_under_root(path, event_root):
            errors.append(f"Clip is outside the selected event root:\n  {path}")
            continue
        resolved = resolve_clip_media_path(clip, event_root)
        if resolved:
            clip["path"] = resolved
        else:
            errors.append(f"Clip file is missing: {path}")
    return errors


def load_glossary(scribe_dir: str) -> str:
    path = os.path.join(scribe_dir, GLOSSARY_FILENAME)
    if not os.path.isfile(path):
        return ""
    with open(path, "r", encoding="utf-8") as f:
        return f.read().strip()


def save_glossary(scribe_dir: str, text: str) -> str:
    os.makedirs(scribe_dir, exist_ok=True)
    path = os.path.join(scribe_dir, GLOSSARY_FILENAME)
    with open(path, "w", encoding="utf-8") as f:
        f.write((text or "").strip())
    return path
