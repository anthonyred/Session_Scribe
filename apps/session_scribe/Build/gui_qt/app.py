"""
gui_qt/app.py

Entry point for the new PySide6 (Qt Widgets) frontend.
Run with:
    python -m gui_qt.app
    python -m gui_qt.app --demo

Tkinter (python -m gui.app) remains the default launcher until Phase Q6 sign-off.
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import sys
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from . import APP_NAME, APP_USER_MODEL_ID
from .theme.manager import ThemeManager, get_cached_app_icon, get_cached_logo_pixmap
from .views.main_window import MainWindow


def _set_app_user_model_id() -> None:
    if sys.platform == "win32":
        try:
            from ctypes import wintypes

            fn = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
            fn.argtypes = [wintypes.LPCWSTR]
            fn.restype = ctypes.c_long
            fn(APP_USER_MODEL_ID)
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    t0 = time.perf_counter()
    parser = argparse.ArgumentParser(description="Session Scribe (PySide6 Qt Shell)")
    parser.add_argument("--demo", action="store_true", help="Open the Phase Q1 design-system & performance demo tab.")
    parser.add_argument("--providers", action="store_true", help="Open directly on the APIs & Providers tab.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _set_app_user_model_id()

    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(get_cached_app_icon())
    # Pre-decode logo once during startup so About dialog opens instantaneously
    get_cached_logo_pixmap(72)

    tm = ThemeManager()
    win = MainWindow(theme_manager=tm, demo=args.demo, open_providers=args.providers)
    tm.apply(app, win)
    win.show()
    app.processEvents()
    logging.getLogger("gui_qt.app").info("Startup to first paint: %.1f ms", (time.perf_counter() - t0) * 1000.0)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
