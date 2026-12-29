"""
gui_qt/workers/async_task.py

Reusable AsyncTask(QRunnable) helper for running disk, manifest, vault,
or compute tasks off the Qt UI thread with typed signals and cancellation.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal


class CancellationToken:
    """Thread-safe cooperative cancellation token."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()


class WorkerSignals(QObject):
    """Typed Qt signals emitted safely from worker threads to UI slots."""

    progress = Signal(int, str)   # (percent 0..100, stage_label)
    result = Signal(object)       # payload
    error = Signal(str)           # error message
    cancelled = Signal()
    finished = Signal()


class AsyncTask(QRunnable):
    """
    Runs ``fn(progress_cb, cancel_token, *args, **kwargs)`` on a QThreadPool thread.
    Emits progress, result, error, cancelled, and finished signals.
    """

    def __init__(
        self,
        fn: Callable[..., Any],
        *args: Any,
        token: Optional[CancellationToken] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__()
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        self.token = token or CancellationToken()
        self.signals = WorkerSignals()
        self.setAutoDelete(False)

    def cancel(self) -> None:
        self.token.cancel()

    def _emit_progress(self, percent: int, stage: str = "") -> None:
        if not self.token.is_cancelled:
            self.signals.progress.emit(max(0, min(100, int(percent))), str(stage))

    def run(self) -> None:
        try:
            if self.token.is_cancelled:
                self.signals.cancelled.emit()
                return
            out = self._fn(self._emit_progress, self.token, *self._args, **self._kwargs)
            if self.token.is_cancelled:
                self.signals.cancelled.emit()
            else:
                self.signals.result.emit(out)
        except Exception as exc:
            if self.token.is_cancelled:
                self.signals.cancelled.emit()
            else:
                self.signals.error.emit(f"{type(exc).__name__}: {exc}")
        finally:
            self.signals.finished.emit()


def run_async(
    fn: Callable[..., Any],
    *args: Any,
    pool: Optional[QThreadPool] = None,
    **kwargs: Any,
) -> AsyncTask:
    """Convenience helper to create and submit an AsyncTask to the global pool."""
    task = AsyncTask(fn, *args, **kwargs)
    (pool or QThreadPool.globalInstance()).start(task)
    return task
