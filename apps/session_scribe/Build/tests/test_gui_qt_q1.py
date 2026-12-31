"""
tests/test_gui_qt_q1.py

Phase Q1 pytest-qt tests (run with QT_QPA_PLATFORM=offscreen).
Synthetic data only — zero real vault or D:\\Events access.
"""

from __future__ import annotations

import ast
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

BUILD_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BUILD_ROOT not in sys.path:
    sys.path.insert(0, BUILD_ROOT)

import pytest
from PySide6.QtCore import QModelIndex, QThreadPool, Qt

from gui_qt.controllers.demo_controller import DemoController
from gui_qt.controllers.shell_controller import ShellController
from gui_qt.theme.manager import ThemeManager, get_cached_logo_pixmap
from gui_qt.theme.qss import build_qss
from gui_qt.theme.tokens import get_palette, verify_palette_contrasts
from gui_qt.views.about_dialog import AboutDialog
from gui_qt.views.components import (
    Badge,
    Banner,
    Card,
    DangerButton,
    EmptyState,
    PrimaryButton,
    ProgressBar,
    SecondaryButton,
    SectionHeader,
    TextField,
    Toast,
    TranscriptTableModel,
)
from gui_qt.views.demo_view import DemoView
from gui_qt.views.main_window import MainWindow
from gui_qt.workers.async_task import AsyncTask, CancellationToken
from gui_qt.workers.watchdog import UIWatchdog


def test_controllers_have_no_qt_imports():
    ctrl_dir = os.path.join(BUILD_ROOT, "gui_qt", "controllers")
    for fn in os.listdir(ctrl_dir):
        if not fn.endswith(".py"):
            continue
        tree = ast.parse(open(os.path.join(ctrl_dir, fn), encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert "PySide6" not in node.module, f"{fn} must not import {node.module}"
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert "PySide6" not in alias.name, f"{fn} must not import {alias.name}"


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_theme_tokens_meet_wcag_aa_and_build_qss(mode):
    results = verify_palette_contrasts(mode)
    assert len(results) >= 10
    for name, info in results.items():
        assert info["passed"], f"[{mode}] {name} failed contrast: {info['ratio']} < 4.5 ({info['fg']} on {info['bg']})"
    qss = build_qss(mode, 1.0)
    assert get_palette(mode)["app_bg"] in qss
    assert ":hover" in qss and ":pressed" in qss and ":focus" in qss and ":disabled" in qss


def test_theme_switch_and_text_scale(qtbot, tmp_path):
    ini = str(tmp_path / "qt_ui.ini")
    tm = ThemeManager(settings_path=ini)
    seen = []
    tm.theme_changed.connect(lambda m, s: seen.append((m, s)))
    assert tm.set_mode("dark") == "dark"
    assert tm.set_mode("light") == "light"
    assert tm.set_text_scale(1.25) == 1.25
    assert ("dark", 1.0) in seen
    assert ("light", 1.25) in seen


def test_window_state_saved_once_on_close_never_on_resize(qtbot, tmp_path):
    ini = str(tmp_path / "qt_ui.ini")
    tm = ThemeManager(settings_path=ini)
    win = MainWindow(theme_manager=tm, demo=False)
    qtbot.addWidget(win)
    win.show()
    qtbot.waitExposed(win)

    # Multiple resizes & moves must NEVER write settings
    for w, h in ((1050, 680), (1180, 740), (1320, 820)):
        win.resize(w, h)
        win.move(40, 40)
        qtbot.wait(5)
    assert not os.path.exists(ini)
    assert win._geometry_saves == 0

    win.close()
    assert win._geometry_saves == 1
    assert os.path.isfile(ini)

    tm2 = ThemeManager(settings_path=ini)
    assert int(tm2.prefs["window_width"]) == 1320
    assert int(tm2.prefs["window_height"]) == 820


def test_design_system_components_and_reserved_error_space(qtbot):
    card = Card()
    qtbot.addWidget(card)
    card.body_layout.addWidget(SectionHeader("Header", "Subtitle"))
    tf = TextField("Event Name", "Placeholder", hint="Helpful hint")
    card.body_layout.addWidget(tf)
    banner = Banner("Initial info", "info")
    card.body_layout.addWidget(banner)
    badge = Badge("Pending", "warn")
    card.body_layout.addWidget(badge)
    pb = ProgressBar("Idle")
    card.body_layout.addWidget(pb)
    pb.set_progress(65, "Scanning...", animate=False)
    assert pb.bar.value() == 65
    assert "Scanning" in pb.stage_label.text()
    btn_p = PrimaryButton("Save")
    btn_s = SecondaryButton("Cancel")
    btn_d = DangerButton("Delete")
    btn_d.setEnabled(False)
    card.body_layout.addWidget(btn_p)
    card.body_layout.addWidget(btn_s)
    card.body_layout.addWidget(btn_d)
    card.body_layout.addWidget(EmptyState("Nothing here", "Empty description"))
    toast = Toast(card)
    card.show()
    qtbot.waitExposed(card)

    h_before = tf.height()
    tf.set_error("Required field")
    assert tf.edit.property("ssInvalid") == "true"
    assert tf.height() == h_before, "TextField height must not jump when error text appears"
    tf.set_error("")
    assert tf.edit.property("ssInvalid") == "false"
    assert tf.height() == h_before

    banner.set_message("Moved", "warn")
    assert banner.kind == "warn"
    banner.set_message("Failed", "error")
    assert banner.kind == "error"
    badge.set_kind("success")
    assert badge.property("ssRole") == "badge-success"
    toast.show_message("Hello toast", duration_ms=500)
    assert toast.label.text() == "Hello toast"
    assert not btn_d.isEnabled()


def test_async_task_signals_result_error_and_cancel(qtbot):
    ctrl = DemoController()
    ws = ctrl.create_synthetic_workspace()
    try:
        # 1. Success path (200 events + 60-clip manifest)
        progress_seen = []
        results = []
        done = []
        t_start = time.perf_counter()
        task = AsyncTask(ctrl.scan_and_load_worker, ws["events_dir"], ws["manifest_path"])
        task.signals.progress.connect(lambda p, s: progress_seen.append((p, s)))
        task.signals.result.connect(lambda r: results.append(r))
        task.signals.finished.connect(lambda: done.append(True))
        QThreadPool.globalInstance().start(task)
        submit_ms = (time.perf_counter() - t_start) * 1000.0
        assert submit_ms < 16.0, f"Submitting worker exceeded 16 ms UI budget: {submit_ms:.2f} ms"
        qtbot.waitUntil(lambda: bool(done), timeout=5000)
        assert results[0]["event_count"] == 200
        assert results[0]["clip_count"] == 60
        assert any(p == 100 for p, _ in progress_seen)

        # 2. Error path
        errors = []
        done2 = []
        task_err = AsyncTask(ctrl.scan_and_load_worker, ws["events_dir"], ws["manifest_path"], simulate_error=True)
        task_err.signals.error.connect(lambda e: errors.append(e))
        task_err.signals.finished.connect(lambda: done2.append(True))
        QThreadPool.globalInstance().start(task_err)
        qtbot.waitUntil(lambda: bool(done2), timeout=5000)
        assert errors and "Simulated worker failure" in errors[0]

        # 3. Cancel path
        cancelled = []
        done3 = []
        token = CancellationToken()
        token.cancel()
        task_cancel = AsyncTask(ctrl.scan_and_load_worker, ws["events_dir"], ws["manifest_path"], token=token)
        task_cancel.signals.cancelled.connect(lambda: cancelled.append(True))
        task_cancel.signals.finished.connect(lambda: done3.append(True))
        QThreadPool.globalInstance().start(task_cancel)
        qtbot.waitUntil(lambda: bool(done3), timeout=5000)
        assert cancelled == [True]
    finally:
        ctrl.cleanup_synthetic_workspace(ws["root"])


def test_transcript_table_model_10k_rows():
    rows = DemoController.generate_transcript_rows(10_000)
    model = TranscriptTableModel(rows)
    assert model.rowCount() == 10_000
    assert model.columnCount() == 4
    idx_last = model.index(9999, 0)
    assert model.data(idx_last) == "10000"
    assert model.headerData(1, Qt.Orientation.Horizontal) == "Speaker"
    assert model.rowCount(QModelIndex()) == 10_000


def test_shell_startup_lazy_tabs_and_budgets(qtbot, tmp_path):
    ini = str(tmp_path / "qt_ui.ini")
    tm = ThemeManager(settings_path=ini)
    wd = UIWatchdog(threshold_ms=50.0)

    t0 = time.perf_counter()
    get_cached_logo_pixmap(72)
    win = MainWindow(theme_manager=tm, demo=False, watchdog=wd)
    qtbot.addWidget(win)
    tm.apply(window=win)
    win.show()
    qtbot.waitExposed(win)
    startup_ms = (time.perf_counter() - t0) * 1000.0
    assert startup_ms < 2000.0, f"Startup exceeded 2000 ms budget: {startup_ms:.1f} ms"

    # Only initial tab page should have been lazily created at startup
    assert len(win._created_pages) == 1

    # Tab switch budget (<= 16 ms after lazy page creation)
    win.tabs.setCurrentIndex(1)
    win.tabs.setCurrentIndex(0)
    t_sw = time.perf_counter()
    win.tabs.setCurrentIndex(1)
    sw_ms = (time.perf_counter() - t_sw) * 1000.0
    assert sw_ms < 16.0, f"Tab switch exceeded 16 ms budget: {sw_ms:.2f} ms"

    # Instant About dialog using cached logo
    t_ab = time.perf_counter()
    dlg = win.show_about_dialog(exec_modal=False)
    about_ms = (time.perf_counter() - t_ab) * 1000.0
    dlg.close()
    assert about_ms < 50.0, f"About dialog open exceeded 50 ms: {about_ms:.2f} ms"

    # Watchdog logs callbacks > 50 ms (clear initial Stage 2 construction event first)
    wd.clear()
    with wd.measure("fast_op"):
        pass
    assert len(wd.events) == 0
    with wd.measure("slow_op"):
        time.sleep(0.06)
    assert len(wd.events) == 1 and wd.events[0]["label"] == "slow_op"


def test_qt_app_user_model_id_and_window_icon(qtbot, tmp_path):
    from gui_qt import APP_USER_MODEL_ID
    from gui_qt.app import _set_app_user_model_id
    from gui_qt.theme.manager import get_cached_app_icon

    assert APP_USER_MODEL_ID == "SessionScribe.App"
    _set_app_user_model_id()
    if sys.platform == "win32":
        import ctypes
        ptr = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.GetCurrentProcessExplicitAppUserModelID(ctypes.byref(ptr))
        if hr == 0 and ptr.value:
            assert ptr.value == "SessionScribe.App"
            ctypes.windll.ole32.CoTaskMemFree(ptr)

    icon = get_cached_app_icon()
    assert not icon.isNull()
    tm = ThemeManager(settings_path=str(tmp_path / "qt_ui.ini"))
    win = MainWindow(theme_manager=tm, demo=False)
    qtbot.addWidget(win)
    assert not win.windowIcon().isNull()
