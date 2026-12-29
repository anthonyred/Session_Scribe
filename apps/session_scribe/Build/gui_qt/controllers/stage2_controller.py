"""
gui_qt/controllers/stage2_controller.py

Pure-Python controller for Stage 2 (ZERO PySide6 imports).
Owns all scribe_core calls, validation rules, and worker functions for AsyncTask.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from scribe_core.clip_probe import ClipProbe
from scribe_core.event_paths import (
    archive_and_clear_manifest,
    derive_event_paths,
    ensure_manifest_uuid,
    get_manifest_event_id,
    get_manifest_uuid,
    inspect_manifest_event_match,
    load_glossary,
    parse_event_date,
    proposed_event_root,
    relink_manifest_to_folder,
    resolve_clip_media_path,
    resolve_media_path_in_event,
)
from scribe_core.manifest import EventDetails, ManifestManager
from scribe_core.media_separator import MediaSeparator, SeparationPreview, SeparationResult, UndoResult
from scribe_core.session_grouper import ClipInfo, PhotoInfo, SessionGrouper, SessionInfo
from scribe_core.time_parser import TimeParser

EVENTS_ROOT = r"D:\Events"


def validate_date_hint(raw: str) -> str:
    """Return a non-blocking hint string for unparseable dates (empty string if valid/blank)."""
    s = (raw or "").strip()
    if not s:
        return ""
    if parse_event_date(s) is None:
        return f"Date hint: '{s}' could not be parsed (e.g. 21 November 2026). Event identity is unaffected."
    return ""


def required_fields_ready(event_root: str, event_name: str, event_date: str) -> bool:
    return bool(event_root.strip() and event_name.strip() and event_date.strip())


def can_move_files(required_ready: bool, has_preview: bool, manifest_unresolved: bool) -> bool:
    """Confirm & Move Files is disabled while manifest notice is unresolved or without a dry-run preview."""
    return bool(required_ready and has_preview and not manifest_unresolved)


def can_save_manifest(required_ready: bool, has_sessions: bool = True) -> bool:
    """Save Manifest is NEVER blocked by the manifest mismatch/moved banner."""
    return bool(required_ready and has_sessions)


def optional_warnings(organiser: str, venue: str) -> List[str]:
    out: List[str] = []
    if not organiser.strip():
        out.append("Organiser is blank (required later for the technical document).")
    if not venue.strip():
        out.append("Venue is blank (required later for the technical document).")
    return out


def parse_speaker_mapping(text: str) -> Tuple[Dict[str, str], List[str]]:
    """
    Parse the paste-a-mapping box syntax:
      VID001.mp4, VID002.mp4 - Speaker Name
      VID003.mp4
      VID004.mp4 - Next Speaker
    Returns (stem_to_speaker_dict, list_of_warnings).
    """
    mapping: Dict[str, str] = {}
    warnings: List[str] = []
    pending_stems: List[str] = []

    for lineno, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if " - " in line or "\t-" in line or re.search(r"\s+-\s*", line):
            parts = re.split(r"\s+-\s+", line, maxsplit=1)
            if len(parts) == 2:
                left, speaker = parts[0].strip(), parts[1].strip()
                tokens = [t.strip() for t in re.split(r"[,;]+", left) if t.strip()]
                for tok in tokens:
                    stem = os.path.splitext(tok)[0].upper()
                    if stem:
                        pending_stems.append(stem)
                if not speaker:
                    warnings.append(f"Line {lineno}: missing speaker name after '-'.")
                    continue
                for stem in pending_stems:
                    mapping[stem] = speaker
                pending_stems.clear()
                continue
        tokens = [t.strip() for t in re.split(r"[,;]+", line) if t.strip()]
        for tok in tokens:
            stem = os.path.splitext(tok)[0].upper()
            if stem:
                pending_stems.append(stem)

    if pending_stems:
        warnings.append(f"Unassigned clip(s) at end of mapping: {', '.join(pending_stems[:5])}")
    return mapping, warnings


def build_mapping_text_from_sessions(sessions: List[SessionInfo]) -> str:
    lines: List[str] = []
    for s in sessions:
        if not s.clips:
            continue
        names = ", ".join(c.filename for c in s.clips)
        lines.append(f"{names} - {s.speaker_name}")
    return "\n".join(lines)


class Stage2Controller:
    """Pure-Python orchestration layer for Stage 2 calling scribe_core."""

    def __init__(self, events_root: str = EVENTS_ROOT) -> None:
        self.events_root = events_root
        self.separator = MediaSeparator()
        self.time_parser = TimeParser()
        self.clip_probe = ClipProbe()

    def resolve_paths(self, event_root: str) -> Optional[Dict[str, str]]:
        r = (event_root or "").strip()
        if not r:
            return None
        return derive_event_paths(r)

    def normalize_selected_folder(self, selected: str) -> Tuple[str, str]:
        """Returns (abs_selected, proposed_event_root)."""
        abs_sel = os.path.abspath(selected.strip())
        return abs_sel, proposed_event_root(abs_sel)

    # ------------------------------------------------------------------
    # Worker functions (designed for AsyncTask(fn, ...))
    # ------------------------------------------------------------------

    def worker_scan_events(self, emit_progress: Callable[[int, str], None], token: Any, events_root: Optional[str] = None) -> List[str]:
        root = events_root or self.events_root
        emit_progress(15, f"Scanning {root}...")
        if not os.path.exists(root):
            raise FileNotFoundError(f"Directory does not exist: {root}")
        items = sorted(
            d for d in os.listdir(root)
            if os.path.isdir(os.path.join(root, d)) and not d.startswith("_")
        )
        if token.is_cancelled:
            return []
        emit_progress(100, f"Found {len(items)} event folder(s).")
        return items

    def worker_load_event(self, emit_progress: Callable[[int, str], None], token: Any, event_root: str) -> Dict[str, Any]:
        emit_progress(10, "Resolving event paths...")
        paths = derive_event_paths(event_root)
        data_dir = paths["data"]
        manifest_path = paths["manifest"]
        data_exists = os.path.isdir(data_dir)
        has_videos = self._data_dir_has_videos(data_dir) if data_exists else False
        glossary = load_glossary(paths["scribe"]) if os.path.isdir(paths["scribe"]) else ""

        base: Dict[str, Any] = {
            "event_root": paths["event_root"],
            "paths": paths,
            "data_exists": data_exists,
            "has_videos": has_videos,
            "glossary": glossary,
            "manifest_state": "missing",  # missing | match | moved | other_event | corrupt
            "match_info": None,
            "legacy_backup": None,
            "event": {},
            "settings": {},
            "sessions": [],
            "clips": [],
            "photos": [],
            "unassigned_photos": [],
            "mapping_text": "",
            "missing_clips": [],
            "new_files": [],
            "error": "",
        }

        if not os.path.isfile(manifest_path):
            emit_progress(100, "No manifest.json found.")
            return base

        emit_progress(35, "Reading manifest.json...")
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            base["manifest_state"] = "corrupt"
            base["error"] = f"Manifest corrupt or unreadable: {exc}"
            emit_progress(100, "Manifest unreadable.")
            return base

        if token.is_cancelled:
            return base

        info = inspect_manifest_event_match(data, manifest_path, paths["event_root"])
        base["match_info"] = info
        if info["status"] == "moved":
            base["manifest_state"] = "moved"
            emit_progress(100, "Event folder moved — awaiting re-link.")
            return base
        if info["status"] != "match":
            base["manifest_state"] = "other_event"
            emit_progress(100, "Manifest belongs to another event.")
            return base

        if info.get("legacy_no_uuid"):
            emit_progress(50, "Adding stable UUID to legacy manifest (with backup)...")
            data, added, bak = ensure_manifest_uuid(manifest_path, data)
            if added:
                base["legacy_backup"] = bak

        emit_progress(70, "Reconstructing sessions and verifying media on disk...")
        ev = data.get("event") or {}
        base["manifest_state"] = "match"
        base["event"] = {
            "event_id": get_manifest_event_id(data),
            "manifest_uuid": get_manifest_uuid(data),
            "name": str(ev.get("name") or ""),
            "date": str(ev.get("date") or ""),
            "organiser": str(ev.get("organiser") or ""),
            "venue": str(ev.get("venue") or ""),
            "sponsors": str(ev.get("sponsors") or ""),
            "speaker_mode": str(ev.get("speaker_mode") or "single"),
        }
        base["settings"] = data.get("settings") or {}

        sessions, clips, photos, unassigned = self._reconstruct_from_manifest(data)
        base["sessions"] = sessions
        base["clips"] = clips
        base["photos"] = photos
        base["unassigned_photos"] = unassigned
        base["mapping_text"] = build_mapping_text_from_sessions(sessions)

        missing_clips = []
        manifest_names = set()
        for c in clips:
            manifest_names.add(c.filename.lower())
            resolved = resolve_clip_media_path(c.to_dict(), paths["event_root"])
            if not resolved:
                missing_clips.append(c.filename)
        new_files = []
        for scan_dir in (paths["videos"], paths["data"]):
            if not os.path.isdir(scan_dir):
                continue
            for fn in sorted(os.listdir(scan_dir)):
                fp = os.path.join(scan_dir, fn)
                if os.path.isfile(fp) and self.separator.classify_extension(fn) == "video":
                    if fn.lower() not in manifest_names:
                        new_files.append(fn)
                        manifest_names.add(fn.lower())
        base["missing_clips"] = missing_clips
        base["new_files"] = new_files
        emit_progress(100, f"Loaded {len(sessions)} session(s), {len(clips)} clip(s).")
        return base

    def worker_relink_manifest(self, emit_progress: Callable[[int, str], None], token: Any, event_root: str) -> Dict[str, Any]:
        emit_progress(25, "Backing up and re-linking manifest...")
        paths = derive_event_paths(event_root)
        _updated, backup_path = relink_manifest_to_folder(paths["manifest"], paths["event_root"])
        loaded = self.worker_load_event(emit_progress, token, paths["event_root"])
        loaded["relink_backup"] = backup_path
        return loaded

    def worker_archive_manifest(self, emit_progress: Callable[[int, str], None], _token: Any, event_root: str) -> str:
        emit_progress(30, "Backing up conflicting manifest...")
        paths = derive_event_paths(event_root)
        backup_path = archive_and_clear_manifest(paths["manifest"])
        emit_progress(100, "Previous manifest backed up.")
        return backup_path

    def worker_dry_run(self, emit_progress: Callable[[int, str], None], _token: Any, event_root: str) -> SeparationPreview:
        emit_progress(20, "Scanning data folder (dry-run, no files moved)...")
        paths = derive_event_paths(event_root)
        preview = self.separator.dry_run(paths["data"])
        emit_progress(100, f"Dry-run: {preview.video_count} videos, {preview.photo_count} photos, {preview.collision_count} collisions.")
        return preview

    def worker_confirm_move(self, emit_progress: Callable[[int, str], None], _token: Any, event_root: str) -> SeparationResult:
        emit_progress(25, "Moving media into Videos/ and Photos/...")
        paths = derive_event_paths(event_root)
        res = self.separator.separate(paths["data"], paths["scribe"])
        emit_progress(100, res.message)
        return res

    def worker_undo_separation(self, emit_progress: Callable[[int, str], None], _token: Any, event_root: str) -> UndoResult:
        emit_progress(25, "Restoring media from move_log.json...")
        paths = derive_event_paths(event_root)
        res = self.separator.undo(paths["scribe"])
        emit_progress(100, res.message)
        return res

    def worker_detect_sessions(
        self,
        emit_progress: Callable[[int, str], None],
        token: Any,
        event_root: str,
        gap_min: float,
        grace_min: float,
        mapping_text: str,
        speaker_mode: str,
    ) -> Dict[str, Any]:
        paths = derive_event_paths(event_root)
        emit_progress(15, "Scanning videos...")
        mapping_dict, map_warnings = parse_speaker_mapping(mapping_text)

        seen_videos: Dict[str, Tuple[str, str]] = {}
        for scan_dir in (paths["videos"], paths["data"]):
            if not os.path.isdir(scan_dir):
                continue
            for fn in os.listdir(scan_dir):
                fp = os.path.join(scan_dir, fn)
                if os.path.isfile(fp) and self.separator.classify_extension(fn) == "video":
                    key = fn.lower()
                    if key not in seen_videos:
                        seen_videos[key] = (fn, fp)

        clips: List[ClipInfo] = []
        total_v = max(1, len(seen_videos))
        for idx, (fn, fp) in enumerate(sorted(seen_videos.values(), key=lambda x: x[0].lower()), 1):
            if token.is_cancelled:
                return {}
            dt, src = self.time_parser.get_timestamp(fp, is_photo=False)
            dur = self.clip_probe.get_duration(fp)
            stem = os.path.splitext(fn)[0].upper()
            spk = mapping_dict.get(stem) or mapping_dict.get(fn.upper())
            clips.append(
                ClipInfo(filename=fn, filepath=fp, start_time=dt, duration=dur, end_time=dt + timedelta(seconds=dur), time_source=src, speaker_name=spk)
            )
            emit_progress(15 + int(45 * idx / total_v), f"Probing clip {idx}/{len(seen_videos)}: {fn}")

        emit_progress(65, "Grouping clips into sessions...")
        grouper = SessionGrouper(gap_threshold_seconds=float(gap_min) * 60.0, photo_grace_seconds=float(grace_min) * 60.0)
        sessions = grouper.group_clips(clips, default_speaker_mode=speaker_mode, mapping_dict=mapping_dict)

        emit_progress(80, "Scanning and assigning photos...")
        seen_photos: Dict[str, Tuple[str, str]] = {}
        for scan_dir in (paths["photos"], paths["data"]):
            if not os.path.isdir(scan_dir):
                continue
            for fn in os.listdir(scan_dir):
                fp = os.path.join(scan_dir, fn)
                if os.path.isfile(fp) and self.separator.classify_extension(fn) == "photo":
                    key = fn.lower()
                    if key not in seen_photos:
                        seen_photos[key] = (fn, fp)

        photos: List[PhotoInfo] = []
        for fn, fp in sorted(seen_photos.values(), key=lambda x: x[0].lower()):
            dt, src = self.time_parser.get_timestamp(fp, is_photo=True)
            photos.append(PhotoInfo(filename=fn, filepath=fp, timestamp=dt, time_source=src))

        sessions, unassigned = grouper.assign_photos(photos, sessions)
        emit_progress(100, f"Detected {len(sessions)} session(s), {len(clips)} clip(s), {len(photos)} photo(s).")
        return {
            "sessions": sessions,
            "clips": clips,
            "photos": photos,
            "unassigned_photos": unassigned,
            "mapping_warnings": map_warnings,
        }

    def worker_save_manifest(
        self,
        emit_progress: Callable[[int, str], None],
        _token: Any,
        event_root: str,
        event_details: EventDetails,
        sessions: List[SessionInfo],
        unassigned_photos: List[PhotoInfo],
        gap_min: float,
        grace_min: float,
    ) -> Dict[str, Any]:
        emit_progress(30, "Saving manifest.json...")
        paths = derive_event_paths(event_root)
        for s in sessions:
            for c in s.clips:
                resolved = resolve_media_path_in_event(c.filepath, c.filename, paths["event_root"], subfolder="Videos")
                if resolved:
                    c.filepath = resolved
            for p in s.photos:
                resolved = resolve_media_path_in_event(p.filepath, p.filename, paths["event_root"], subfolder="Photos")
                if resolved:
                    p.filepath = resolved
        for p in unassigned_photos:
            resolved = resolve_media_path_in_event(p.filepath, p.filename, paths["event_root"], subfolder="Photos")
            if resolved:
                p.filepath = resolved

        settings = {
            "session_gap_threshold_seconds": float(gap_min) * 60.0,
            "photo_grace_seconds": float(grace_min) * 60.0,
        }
        manifest_path, warnings = ManifestManager.save_manifest(
            scribe_dir=paths["scribe"],
            event=event_details,
            sessions=sessions,
            unassigned_photos=unassigned_photos,
            settings_used=settings,
            event_root=paths["event_root"],
        )
        emit_progress(100, f"Saved manifest to {manifest_path}.")
        return {
            "manifest_path": manifest_path,
            "warnings": warnings,
            "event_id": event_details.event_id or "",
            "manifest_uuid": event_details.manifest_uuid or "",
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _data_dir_has_videos(self, data_dir: str) -> bool:
        for scan_dir in (data_dir, os.path.join(data_dir, "Videos")):
            if not os.path.isdir(scan_dir):
                continue
            for fn in os.listdir(scan_dir):
                if os.path.isfile(os.path.join(scan_dir, fn)) and self.separator.classify_extension(fn) == "video":
                    return True
        return False

    @staticmethod
    def _reconstruct_from_manifest(
        data: Dict[str, Any],
    ) -> Tuple[List[SessionInfo], List[ClipInfo], List[PhotoInfo], List[PhotoInfo]]:
        ev = data.get("event") or {}
        sessions: List[SessionInfo] = []
        clips: List[ClipInfo] = []
        photos: List[PhotoInfo] = []
        unassigned: List[PhotoInfo] = []

        for s_dict in data.get("sessions", []):
            s_clips: List[ClipInfo] = []
            for c_dict in s_dict.get("clips", []):
                st = datetime.fromisoformat(c_dict["start_time"]) if c_dict.get("start_time") else None
                et = datetime.fromisoformat(c_dict["end_time"]) if c_dict.get("end_time") else None
                c = ClipInfo(
                    filename=c_dict.get("name", ""),
                    filepath=c_dict.get("path", ""),
                    start_time=st,
                    duration=c_dict.get("duration", 0.0),
                    end_time=et,
                    time_source=c_dict.get("time_source", "filename"),
                    speaker_name=c_dict.get("speaker_name") or s_dict.get("speaker"),
                    person_id=c_dict.get("person_id"),
                )
                s_clips.append(c)
                clips.append(c)
            s_photos: List[PhotoInfo] = []
            for p_dict in s_dict.get("photos", []):
                pts = datetime.fromisoformat(p_dict["timestamp"]) if p_dict.get("timestamp") else None
                p = PhotoInfo(
                    filename=p_dict.get("name", ""),
                    filepath=p_dict.get("path", ""),
                    timestamp=pts,
                    assigned_session_id=p_dict.get("assigned_session_id", s_dict.get("session_id")),
                    assigned_speaker=p_dict.get("assigned_speaker", s_dict.get("speaker")),
                    assignment_status=p_dict.get("status", "Assigned"),
                    time_source=p_dict.get("time_source", "filename"),
                )
                s_photos.append(p)
                photos.append(p)
            sess = SessionInfo(
                session_id=s_dict.get("session_id", len(sessions) + 1),
                speaker_name=s_dict.get("speaker", f"Speaker {len(sessions) + 1}"),
                clips=s_clips,
                photos=s_photos,
                start_time=datetime.fromisoformat(s_dict["start_time"]) if s_dict.get("start_time") else None,
                end_time=datetime.fromisoformat(s_dict["end_time"]) if s_dict.get("end_time") else None,
                speaker_mode=s_dict.get("speaker_mode", ev.get("speaker_mode", "single")),
                roster=s_dict.get("roster", []),
            )
            sessions.append(sess)

        for p_dict in data.get("unassigned_photos", []):
            pts = datetime.fromisoformat(p_dict["timestamp"]) if p_dict.get("timestamp") else None
            p = PhotoInfo(
                filename=p_dict.get("name", ""),
                filepath=p_dict.get("path", ""),
                timestamp=pts,
                assigned_session_id=None,
                assigned_speaker=None,
                assignment_status=p_dict.get("status", "Unassigned"),
                time_source=p_dict.get("time_source", "filename"),
            )
            unassigned.append(p)
            photos.append(p)
        return sessions, clips, photos, unassigned
