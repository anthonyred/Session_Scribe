"""
gui_qt/controllers/event_context.py

Pure-Python shared EventContext (zero Qt imports).
Synchronizes the currently selected event across Stage 1 (APIs / Voices),
Stage 2, and Stage 3 without ever writing to the event folder itself.

Tracks:
  - current_event_root / current_event_name
  - recent_events (up to 8 normalized paths, MRU order, persisted in ui.ini)
  - reopen_last_event (bool, default False)
  - per-event model mode ("local" | "cloud", persisted in ui.ini)
"""

from __future__ import annotations

import os
from typing import Callable, Dict, List, Optional

MAX_RECENT_EVENTS = 8
ListenerFn = Callable[[str, str, str], None]  # (event_root, event_name, source)


def _norm_key(path: str) -> str:
    return os.path.normcase(os.path.normpath((path or "").strip()))


class EventContext:
    """Shared observable event selection state for all Qt tabs."""

    def __init__(
        self,
        recent_events: Optional[List[str]] = None,
        reopen_last_event: bool = False,
        event_model_modes: Optional[Dict[str, str]] = None,
    ) -> None:
        self._current_root: str = ""
        self._current_name: str = ""
        self._recent: List[str] = []
        self._reopen_last_event: bool = bool(reopen_last_event)
        self._model_modes: Dict[str, str] = {}
        self._listeners: List[ListenerFn] = []
        if recent_events:
            self.set_recent_events(recent_events)
        if event_model_modes:
            for k, v in event_model_modes.items():
                mv = str(v).strip().lower()
                if k and mv in ("local", "cloud"):
                    self._model_modes[_norm_key(k)] = mv

    @property
    def current_event_root(self) -> str:
        return self._current_root

    @property
    def current_event_name(self) -> str:
        return self._current_name

    @property
    def recent_events(self) -> List[str]:
        return list(self._recent)

    @property
    def reopen_last_event(self) -> bool:
        return self._reopen_last_event

    @reopen_last_event.setter
    def reopen_last_event(self, value: bool) -> None:
        self._reopen_last_event = bool(value)

    def add_listener(self, cb: ListenerFn) -> None:
        if cb not in self._listeners:
            self._listeners.append(cb)

    def remove_listener(self, cb: ListenerFn) -> None:
        if cb in self._listeners:
            self._listeners.remove(cb)

    def set_recent_events(self, paths: List[str]) -> None:
        seen = set()
        cleaned: List[str] = []
        for p in paths:
            s = (p or "").strip()
            if not s:
                continue
            norm = os.path.normpath(s)
            key = os.path.normcase(norm)
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(norm)
            if len(cleaned) >= MAX_RECENT_EVENTS:
                break
        self._recent = cleaned

    def set_current_event(self, event_root: str, event_name: str = "", source: str = "") -> bool:
        """
        Update the shared current event. NEVER writes to the event folder.
        Returns True if the event changed or gained a display name.
        """
        raw = (event_root or "").strip()
        norm = os.path.normpath(raw) if raw else ""
        name = (event_name or "").strip()
        if not name and norm:
            name = os.path.basename(norm.rstrip("\\/")) or norm

        if norm:
            key = os.path.normcase(norm)
            self._recent = [norm] + [p for p in self._recent if os.path.normcase(p) != key]
            self._recent = self._recent[:MAX_RECENT_EVENTS]

        changed = (
            os.path.normcase(norm) != os.path.normcase(self._current_root)
            or (name and name != self._current_name)
        )
        self._current_root = norm
        self._current_name = name

        if changed:
            for cb in list(self._listeners):
                try:
                    cb(self._current_root, self._current_name, source)
                except Exception:
                    pass
        return changed

    def get_model_mode(self, event_root: str) -> Optional[str]:
        key = _norm_key(event_root)
        if not key:
            return None
        return self._model_modes.get(key)

    def set_model_mode(self, event_root: str, mode: str) -> None:
        key = _norm_key(event_root)
        mv = (mode or "").strip().lower()
        if key and mv in ("local", "cloud"):
            self._model_modes[key] = mv

    def load_from_prefs(self, prefs: Dict[str, object]) -> None:
        rec = prefs.get("recent_events")
        if isinstance(rec, list):
            self.set_recent_events([str(x) for x in rec])
        self._reopen_last_event = bool(prefs.get("reopen_last_event", False))
        modes = prefs.get("event_model_modes")
        if isinstance(modes, dict):
            self._model_modes.clear()
            for k, v in modes.items():
                mv = str(v).strip().lower()
                if k and mv in ("local", "cloud"):
                    self._model_modes[_norm_key(str(k))] = mv

    def to_prefs_payload(self) -> Dict[str, object]:
        return {
            "recent_events": list(self._recent[:MAX_RECENT_EVENTS]),
            "reopen_last_event": bool(self._reopen_last_event),
            "event_model_modes": dict(self._model_modes),
        }
