"""
gui_qt/workers/watchdog.py

UI-thread stall watchdog for gui_qt.
Logs any UI-thread callback or scoped interaction exceeding threshold_ms (default 50 ms).
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from typing import Dict, Iterator, List

logger = logging.getLogger("gui_qt.watchdog")


class UIWatchdog:
    """Tracks and logs slow UI-thread callbacks (> threshold_ms)."""

    def __init__(self, threshold_ms: float = 50.0) -> None:
        self.threshold_ms = threshold_ms
        self.events: List[Dict[str, object]] = []

    def clear(self) -> None:
        self.events.clear()

    @contextmanager
    def measure(self, label: str) -> Iterator[None]:
        t0 = time.perf_counter()
        try:
            yield
        finally:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if dt_ms > self.threshold_ms:
                rec = {"label": label, "duration_ms": round(dt_ms, 2)}
                self.events.append(rec)
                logger.warning("UI stall detected: %s took %.1f ms (> %.1f ms)", label, dt_ms, self.threshold_ms)
