"""
scribe_core/subprocess_utils.py

Shared child-process execution helpers that prevent console window flashing
on Windows (especially when running under pythonw.exe without an attached
console) by consistently setting CREATE_NO_WINDOW and a hidden STARTUPINFO.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any, Dict, Sequence

CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
STARTF_USESHOWWINDOW: int = getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
SW_HIDE: int = getattr(subprocess, "SW_HIDE", 0)

_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_SUBPROCESS_POPEN = subprocess.Popen


def hidden_subprocess_kwargs(
    creationflags: int = 0,
    startupinfo: Any = None,
) -> Dict[str, Any]:
    """
    Return keyword arguments forcing hidden window creation on Windows
    (CREATE_NO_WINDOW + STARTF_USESHOWWINDOW/SW_HIDE). Returns empty dict on POSIX.
    """
    if sys.platform != "win32":
        result: Dict[str, Any] = {}
        if creationflags:
            result["creationflags"] = creationflags
        if startupinfo is not None:
            result["startupinfo"] = startupinfo
        return result

    flags = int(creationflags or 0) | CREATE_NO_WINDOW
    si = startupinfo
    if si is None:
        si = subprocess.STARTUPINFO()
    si.dwFlags |= STARTF_USESHOWWINDOW
    si.wShowWindow = SW_HIDE
    return {
        "creationflags": flags,
        "startupinfo": si,
    }


def run_hidden(cmd: Sequence[str] | str, **kwargs: Any) -> subprocess.CompletedProcess:
    """
    Execute a child command synchronously with hidden window flags on Windows.
    Preserves compatibility with mocked subprocess.run functions in tests.
    """
    merged = dict(kwargs)
    hidden_kw = hidden_subprocess_kwargs(
        creationflags=merged.pop("creationflags", 0),
        startupinfo=merged.pop("startupinfo", None),
    )
    if sys.platform == "win32":
        try:
            return subprocess.run(cmd, **merged, **hidden_kw)
        except TypeError as exc:
            # Allow test stubs that mock subprocess.run without **kwargs
            if subprocess.run is not _ORIG_SUBPROCESS_RUN and (
                "creationflags" in str(exc) or "startupinfo" in str(exc)
            ):
                return subprocess.run(cmd, **kwargs)
            raise
    return subprocess.run(cmd, **kwargs)


def popen_hidden(cmd: Sequence[str] | str, **kwargs: Any) -> subprocess.Popen:
    """
    Launch a child process asynchronously with hidden window flags on Windows.
    Preserves compatibility with mocked subprocess.Popen callables in tests.
    """
    merged = dict(kwargs)
    hidden_kw = hidden_subprocess_kwargs(
        creationflags=merged.pop("creationflags", 0),
        startupinfo=merged.pop("startupinfo", None),
    )
    if sys.platform == "win32":
        try:
            return subprocess.Popen(cmd, **merged, **hidden_kw)
        except TypeError as exc:
            if subprocess.Popen is not _ORIG_SUBPROCESS_POPEN and (
                "creationflags" in str(exc) or "startupinfo" in str(exc)
            ):
                return subprocess.Popen(cmd, **kwargs)
            raise
    return subprocess.Popen(cmd, **kwargs)


def install_hidden_subprocess_defaults() -> None:
    """
    Ensure third-party libraries (e.g. openai-whisper audio.load_audio) running
    inside a GUI/worker process on Windows inherit CREATE_NO_WINDOW + SW_HIDE.
    Idempotent and safe under mocks.
    """
    if sys.platform != "win32":
        return
    if getattr(subprocess.Popen, "_ss_hidden_wrapped", False):
        return

    base_popen = subprocess.Popen

    class _HiddenDefaultPopen(base_popen):  # type: ignore[misc]
        _ss_hidden_wrapped = True

        def __init__(self, *args: Any, **kwargs: Any):
            hidden_kw = hidden_subprocess_kwargs(
                creationflags=kwargs.pop("creationflags", 0),
                startupinfo=kwargs.pop("startupinfo", None),
            )
            kwargs.update(hidden_kw)
            super().__init__(*args, **kwargs)

    subprocess.Popen = _HiddenDefaultPopen  # type: ignore[assignment]
