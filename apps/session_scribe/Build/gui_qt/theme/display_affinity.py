"""
gui_qt/theme/display_affinity.py

Windows SetWindowDisplayAffinity wrapper with explicit ctypes argtypes/restype.
Used ONLY while a PIN-protected API key preview is visible so screenshots and
screen recordings exclude the window during preview, and restored to WDA_NONE
immediately when the preview hides.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
from typing import Tuple

WDA_NONE = 0x00000000
WDA_MONITOR = 0x00000001
WDA_EXCLUDEFROMCAPTURE = 0x00000011

_USER32 = None
if sys.platform == "win32":
    _USER32 = ctypes.WinDLL("user32", use_last_error=True)
    _USER32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    _USER32.SetWindowDisplayAffinity.restype = wintypes.BOOL


def set_window_capture_excluded(hwnd: int, excluded: bool) -> Tuple[bool, int]:
    """
    Set capture exclusion on *hwnd*.
    - excluded=True: tries WDA_EXCLUDEFROMCAPTURE, falls back to WDA_MONITOR.
    - excluded=False: restores WDA_NONE.
    Returns (succeeded, affinity_applied).
    """
    if sys.platform != "win32" or _USER32 is None or not hwnd:
        return False, WDA_NONE
    handle = int(hwnd)
    if excluded:
        ok = bool(_USER32.SetWindowDisplayAffinity(handle, WDA_EXCLUDEFROMCAPTURE))
        if ok:
            return True, WDA_EXCLUDEFROMCAPTURE
        ok_fb = bool(_USER32.SetWindowDisplayAffinity(handle, WDA_MONITOR))
        return ok_fb, WDA_MONITOR if ok_fb else WDA_NONE
    ok_none = bool(_USER32.SetWindowDisplayAffinity(handle, WDA_NONE))
    return ok_none, WDA_NONE
