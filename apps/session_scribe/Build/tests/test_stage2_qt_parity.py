"""
tests/test_stage2_qt_parity.py

Phase Q2 parity & offscreen pytest-qt tests for gui_qt Stage 2.
Verifies identical manifest JSON output against scribe_core directly across:
  - new event, existing manifest, renamed/moved folder + re-link,
    copied/other-event manifest + archive, legacy UUID auto-add,
    dry-run, confirm move, undo, detect sessions, save manifest.
Also verifies UI rules (Enroll disabled tooltip, Save never blocked while Move blocked,
date blur hint with zero layout jump, long path elision tooltip, zero Qt imports in controllers).
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import sys
import time
from datetime import datetime, timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

BUILD_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BUILD_ROOT not in sys.path:
    sys.path.insert(0, BUILD_ROOT)

import pytest

from scribe_core.event_paths import derive_event_paths, get_manifest_uuid
from scribe_core.manifest import EventDetails, ManifestManager
from scribe_core.session_grouper import ClipInfo, SessionInfo

from gui_qt.controllers.stage2_controller import (
    Stage2Controller,
    can_move_files,
    can_save_manifest,
    parse_speaker_mapping,
    validate_date_hint,
)
from gui_qt.theme.manager import ThemeManager
from gui_qt.views.main_window import MainWindow
from gui_qt.views.stage2_view import Stage2View
from gui_qt.workers.async_task import CancellationToken


def _noop_emit(_pct, _stage=""):
    pass


def _make_synthetic_media_event(base_dir: str, folder: str = "21.Oracle event", flat: bool = True):
    root = os.path.join(base_dir, folder)
    paths = derive_event_paths(root)
    os.makedirs(paths["data"], exist_ok=True)
    os.makedirs(paths["scribe"], exist_ok=True)
    target_v = paths["data"] if flat else paths["videos"]
    target_p = paths["data"] if flat else paths["photos"]
    os.makedirs(target_v, exist_ok=True)
    os.makedirs(target_p, exist_ok=True)
    v1 = os.path.join(target_v, "20261121_090000_VID001.mp4")
    v2 = os.path.join(target_v, "20261121_090500_VID002.mp4")
    p1 = os.path.join(target_p, "20261121_090200_IMG001.jpg")
    for fp in (v1, v2, p1):
        with open(fp, "wb") as f:
            f.write(b"\x00" * 128)
    return root, paths, [v1, v2], [p1]


def test_stage2_controller_has_no_qt_imports():
    path = os.path.join(BUILD_ROOT, "gui_qt", "controllers", "stage2_controller.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert "PySide6" not in node.module
        elif isinstance(node, ast.Import):
            for a in node.names:
                assert "PySide6" not in a.name


def test_parity_new_dry_run_confirm_undo_detect_save(tmp_path):
    ctrl = Stage2Controller(events_root=str(tmp_path))
    root, paths, _, _ = _make_synthetic_media_event(str(tmp_path), flat=True)
    tok = CancellationToken()

    # 1. New event (no manifest)
    loaded = ctrl.worker_load_event(_noop_emit, tok, root)
    assert loaded["manifest_state"] == "missing"
    assert loaded["data_exists"] is True
    assert loaded["has_videos"] is True

    # 2. Dry-run
    preview = ctrl.worker_dry_run(_noop_emit, tok, root)
    assert preview.video_count == 2
    assert preview.photo_count == 1

    # 3. Confirm move
    sep_res = ctrl.worker_confirm_move(_noop_emit, tok, root)
    assert sep_res.success
    assert os.path.isfile(os.path.join(paths["videos"], "20261121_090000_VID001.mp4"))
    assert os.path.isfile(os.path.join(paths["photos"], "20261121_090200_IMG001.jpg"))

    # 4. Undo separation
    undo_res = ctrl.worker_undo_separation(_noop_emit, tok, root)
    assert undo_res.success
    assert os.path.isfile(os.path.join(paths["data"], "20261121_090000_VID001.mp4"))

    # 5. Detect sessions + save manifest (compare JSON shape to scribe_core directly)
    det = ctrl.worker_detect_sessions(
        _noop_emit, tok, root, 10.0, 3.0, "20261121_090000_VID001, 20261121_090500_VID002 - Alice", "single"
    )
    assert len(det["clips"]) == 2
    assert len(det["sessions"]) >= 1

    ev = EventDetails(event_name="Utsavam", date="21 November 2026", organiser="Org", venue="Hall", event_id="evt_parity_1", manifest_uuid="uuid-parity-1")
    saved = ctrl.worker_save_manifest(_noop_emit, tok, root, ev, det["sessions"], det["unassigned_photos"], 10.0, 3.0)
    qt_json = json.loads(open(saved["manifest_path"], encoding="utf-8").read())

    direct_json = ManifestManager.build_manifest(
        EventDetails(event_name="Utsavam", date="21 November 2026", organiser="Org", venue="Hall", event_id="evt_parity_1", manifest_uuid="uuid-parity-1"),
        det["sessions"],
        det["unassigned_photos"],
        {"session_gap_threshold_seconds": 600.0, "photo_grace_seconds": 180.0},
        event_root=root,
    )
    qt_json.pop("created_at", None)
    direct_json.pop("created_at", None)
    assert qt_json == direct_json

    # 6. Existing manifest reload
    reloaded = ctrl.worker_load_event(_noop_emit, tok, root)
    assert reloaded["manifest_state"] == "match"
    assert reloaded["event"]["manifest_uuid"] == "uuid-parity-1"
    assert reloaded["event"]["name"] == "Utsavam"


def test_parity_moved_copied_and_legacy_manifests(tmp_path):
    ctrl = Stage2Controller(events_root=str(tmp_path))
    tok = CancellationToken()

    # Renamed / moved folder -> moved -> re-link with backup
    old_root, old_paths, _, _ = _make_synthetic_media_event(str(tmp_path), folder="Old_Name")
    ev = EventDetails(event_name="Utsavam", date="21 Novmeber 2026", organiser="Org", venue="Hall")
    ManifestManager.save_manifest(old_paths["scribe"], ev, [], [], {}, event_root=old_root)
    new_root = os.path.join(str(tmp_path), "21.Oracle event")
    os.rename(old_root, new_root)

    moved = ctrl.worker_load_event(_noop_emit, tok, new_root)
    assert moved["manifest_state"] == "moved"
    relinked = ctrl.worker_relink_manifest(_noop_emit, tok, new_root)
    assert relinked["manifest_state"] == "match"
    assert relinked["relink_backup"] and os.path.isfile(relinked["relink_backup"])
    assert relinked["event"]["manifest_uuid"] == ev.manifest_uuid

    # Copied manifest from still-existing event -> other_event -> archive with backup
    other_root, other_paths, _, _ = _make_synthetic_media_event(str(tmp_path), folder="Other_Event")
    shutil.copy2(derive_event_paths(new_root)["manifest"], other_paths["manifest"])
    other = ctrl.worker_load_event(_noop_emit, tok, other_root)
    assert other["manifest_state"] == "other_event"
    bak = ctrl.worker_archive_manifest(_noop_emit, tok, other_root)
    assert os.path.isfile(bak)
    assert not os.path.exists(other_paths["manifest"])

    # Legacy manifest with no manifest_uuid -> auto-added with backup
    leg_root, leg_paths, _, _ = _make_synthetic_media_event(str(tmp_path), folder="Legacy_Event")
    ManifestManager.save_manifest(leg_paths["scribe"], EventDetails("Leg", "1 May 2026", "O", "V"), [], [], {}, event_root=leg_root)
    raw = json.loads(open(leg_paths["manifest"], encoding="utf-8").read())
    raw.pop("manifest_uuid", None)
    with open(leg_paths["manifest"], "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
    leg_loaded = ctrl.worker_load_event(_noop_emit, tok, leg_root)
    assert leg_loaded["manifest_state"] == "match"
    assert leg_loaded["legacy_backup"] and os.path.isfile(leg_loaded["legacy_backup"])
    assert bool(get_manifest_uuid(json.loads(open(leg_paths["manifest"], encoding="utf-8").read())))


def test_stage2_view_rules_tooltips_and_gating(qtbot, tmp_path):
    ini = str(tmp_path / "qt_ui.ini")
    tm = ThemeManager(settings_path=ini)
    win = MainWindow(theme_manager=tm, demo=False)
    qtbot.addWidget(win)
    win.show()
    qtbot.waitExposed(win)

    # Without --demo, Stage 2 opens for real (not placeholder) and Stage 3 stays placeholder.
    # In Q4, Enroll Voice Profile is LIVE when wired via MainWindow.
    s2_idx = next(i for i, sp in win._tab_specs.items() if sp.key == "stage2")
    s2 = win._created_pages[s2_idx]
    assert isinstance(s2, Stage2View)
    assert s2.btn_enroll.isEnabled()
    assert "Vault v2" in s2.btn_enroll.toolTip()

    # Date blur hint + zero height jump
    h0 = s2.date_field.height()
    s2.date_field.setText("21 Novmeber 2026")
    s2._on_date_blur()
    assert "could not be parsed" in s2.date_field.message_label.text()
    assert s2.date_field.height() == h0

    # Long path elision keeps full path in tooltip
    long_root = os.path.join(str(tmp_path), "very_long_" * 8 + "event")
    s2._update_resolved_paths(long_root)
    assert s2.lbl_path_root.toolTip() == os.path.abspath(long_root)

    # Gating: moved notice disables Move Files, NEVER disables Save Manifest
    s2.folder_field.setText(long_root)
    s2.name_field.setText("Utsavam")
    s2.date_field.setText("21 November 2026")
    s2.sessions = [SessionInfo(session_id=1, speaker_name="S01", clips=[])]
    s2.current_preview = object()  # simulate existing dry-run preview
    s2._show_moved_notice({"stored_event_root": r"C:\Old\Path"})
    assert not s2.btn_confirm_move.isEnabled()
    assert s2.btn_save.isEnabled()
    assert not can_move_files(True, True, True)
    assert can_save_manifest(True, True)

    # Async load submit stays < 16 ms
    root, paths, _, _ = _make_synthetic_media_event(str(tmp_path), folder="Async_Ev")
    t0 = time.perf_counter()
    done = []
    task = s2.load_event_folder(root)
    task.signals.finished.connect(lambda: done.append(True))
    assert (time.perf_counter() - t0) * 1000.0 < 16.0
    qtbot.waitUntil(lambda: bool(done), timeout=5000)
    win.close()


def test_mapping_parser_blocks():
    m, warns = parse_speaker_mapping("VID001.mp4, VID002.mp4 - Alice\nVID003.mp4\nVID004 - Bob")
    assert m == {"VID001": "Alice", "VID002": "Alice", "VID003": "Bob", "VID004": "Bob"}
    assert warns == []
    assert "could not be parsed" in validate_date_hint("21 Novmeber 2026")
    assert validate_date_hint("21 November 2026") == ""
