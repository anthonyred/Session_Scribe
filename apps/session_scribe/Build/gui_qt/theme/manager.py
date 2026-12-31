"""
gui_qt/theme/manager.py

Manages System / Light / Dark mode, Windows dark title bar, text scaling,
and settings persistence (honoring SESSION_SCRIBE_DATA_DIR override for tests).
"""

from __future__ import annotations

import os
import sys
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QGuiApplication, QIcon, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from .settings import load_ui_settings, save_ui_settings
from .qss import build_qss
from .tokens import TEXT_SCALE_DEFAULT, TEXT_SCALE_MAX, TEXT_SCALE_MIN, get_palette

_BUILD_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_ICONS_DIR = os.path.join(os.path.dirname(__file__), "..", "resources", "icons")
_LOGO_PNG_PATH = os.path.join(_BUILD_ROOT, "assets", "icons", "session_scribe_logo_1024.png")
_APP_ICO_PATH = os.path.join(_BUILD_ROOT, "assets", "icons", "session_scribe.ico")

_CACHED_LOGO_PIXMAP: Optional[QPixmap] = None
_CACHED_APP_ICON: Optional[QIcon] = None


def get_cached_logo_pixmap(size: int = 72) -> QPixmap:
    """Pre-decode and cache the app logo once for instant About dialog opening."""
    global _CACHED_LOGO_PIXMAP
    if _CACHED_LOGO_PIXMAP is None:
        if os.path.isfile(_LOGO_PNG_PATH):
            pm = QPixmap(_LOGO_PNG_PATH)
            _CACHED_LOGO_PIXMAP = pm
        else:
            _CACHED_LOGO_PIXMAP = QPixmap()
    if _CACHED_LOGO_PIXMAP.isNull():
        return _CACHED_LOGO_PIXMAP
    return _CACHED_LOGO_PIXMAP.scaled(
        size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
    )


def get_cached_app_icon() -> QIcon:
    """Pre-load and cache the window icon once."""
    global _CACHED_APP_ICON
    if _CACHED_APP_ICON is None:
        if os.path.isfile(_APP_ICO_PATH):
            _CACHED_APP_ICON = QIcon(_APP_ICO_PATH)
        else:
            _CACHED_APP_ICON = QIcon()
    return _CACHED_APP_ICON


def get_icon_path(name: str) -> str:
    return os.path.join(_ICONS_DIR, f"{name}.svg")


def detect_system_theme() -> str:
    """Follow Windows/OS theme preference ('dark' or 'light')."""
    try:
        app = QGuiApplication.instance()
        if app is not None and hasattr(app, "styleHints"):
            hints = app.styleHints()
            if hasattr(hints, "colorScheme"):
                scheme = hints.colorScheme()
                if scheme == Qt.ColorScheme.Dark:
                    return "dark"
                if scheme == Qt.ColorScheme.Light:
                    return "light"
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return "light" if val == 1 else "dark"
        except Exception:
            pass
    return "light"


def apply_windows_dark_title_bar(widget: QWidget, is_dark: bool) -> None:
    """Set DWM immersive dark mode attribute on Windows (no Win32 <Map> hooks)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        hwnd = int(widget.winId())
        val = ctypes.c_int(1 if is_dark else 0)
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win11 / Win10 2004+)
        hr = dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 20, ctypes.byref(val), ctypes.sizeof(val))
        if hr != 0:
            dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 19, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


class ThemeManager(QObject):
    """Central runtime theme controller for gui_qt."""

    theme_changed = Signal(str, float)  # (resolved_mode, text_scale)

    def __init__(self, settings_path: Optional[str] = None):
        super().__init__()
        self.settings_path = settings_path
        self.prefs: Dict[str, Any] = load_ui_settings(settings_path) if settings_path else load_ui_settings()
        self.mode_setting: str = str(self.prefs.get("theme", "system")).lower()
        if self.mode_setting not in ("system", "light", "dark"):
            self.mode_setting = "system"
        self.text_scale: float = float(self.prefs.get("text_scale", TEXT_SCALE_DEFAULT))
        self.text_scale = max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, self.text_scale))

    def resolved_mode(self) -> str:
        if self.mode_setting == "system":
            return detect_system_theme()
        return self.mode_setting

    def palette(self) -> Dict[str, Any]:
        return get_palette(self.resolved_mode())

    def apply(self, app: Optional[QApplication] = None, window: Optional[QWidget] = None) -> str:
        mode = self.resolved_mode()
        qss = build_qss(mode, self.text_scale)
        target_app = app or QApplication.instance()
        if target_app is not None:
            target_app.setStyleSheet(qss)
        if window is not None:
            apply_windows_dark_title_bar(window, mode == "dark")
        self.theme_changed.emit(mode, self.text_scale)
        return mode

    def set_mode(self, mode: str, app: Optional[QApplication] = None, window: Optional[QWidget] = None) -> str:
        m = mode.lower().strip()
        if m not in ("system", "light", "dark"):
            raise ValueError(f"Unsupported theme mode: {mode}")
        self.mode_setting = m
        self.prefs["theme"] = m
        return self.apply(app, window)

    def set_text_scale(self, scale: float, app: Optional[QApplication] = None, window: Optional[QWidget] = None) -> float:
        clamped = max(TEXT_SCALE_MIN, min(TEXT_SCALE_MAX, round(float(scale), 2)))
        self.text_scale = clamped
        self.prefs["text_scale"] = clamped
        self.apply(app, window)
        return clamped

    def save_prefs(self, extra: Optional[Dict[str, Any]] = None) -> None:
        if extra:
            self.prefs.update(extra)
        if self.settings_path:
            save_ui_settings(self.prefs, self.settings_path)
        else:
            save_ui_settings(self.prefs)
