"""
gui_qt/theme/settings.py

Atomic UI settings load/save for Session Scribe Qt.
Honors SESSION_SCRIBE_DATA_DIR override (used by tests) before LOCALAPPDATA.
Never writes to event folders.
"""

from __future__ import annotations

import configparser
import json
import os
from typing import Any, Dict, Optional


def default_settings_dir() -> str:
    override = os.environ.get("SESSION_SCRIBE_DATA_DIR", "").strip()
    if override:
        return os.path.abspath(override)
    base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    return os.path.join(base, "SessionScribe")


def default_ini_path() -> str:
    return os.path.join(default_settings_dir(), "ui.ini")


def default_json_path() -> str:
    return os.path.join(default_settings_dir(), "qt_ui_settings.json")


def load_ui_settings(custom_path: Optional[str] = None) -> Dict[str, Any]:
    """Load UI preferences from ui.ini or JSON fallback."""
    target_ini = custom_path if (custom_path and custom_path.endswith(".ini")) else default_ini_path()
    target_json = custom_path if (custom_path and custom_path.endswith(".json")) else default_json_path()

    defaults: Dict[str, Any] = {
        "theme": "system",
        "text_scale": 1.0,
        "table_density": "comfortable",
        "window_width": 1220,
        "window_height": 780,
        "window_x": -1,
        "window_y": -1,
        "window_maximized": False,
        "column_widths": {},
        "quota_mode": "rate_limit",
        "rate_limit_per_min": 40,
        "recent_events": [],
        "reopen_last_event": False,
        "event_model_modes": {},
    }

    if os.path.isfile(target_ini):
        try:
            config = configparser.ConfigParser()
            config.read(target_ini, encoding="utf-8")
            if "Display" in config:
                sec = config["Display"]
                if "theme" in sec:
                    defaults["theme"] = sec.get("theme", "system")
                if "text_scale" in sec:
                    defaults["text_scale"] = float(sec.get("text_scale", "1.0"))
                if "table_density" in sec:
                    defaults["table_density"] = sec.get("table_density", "comfortable")
                if "window_width" in sec:
                    defaults["window_width"] = int(sec.get("window_width", "1220"))
                if "window_height" in sec:
                    defaults["window_height"] = int(sec.get("window_height", "780"))
                if "window_x" in sec:
                    defaults["window_x"] = int(sec.get("window_x", "-1"))
                if "window_y" in sec:
                    defaults["window_y"] = int(sec.get("window_y", "-1"))
                if "window_maximized" in sec:
                    defaults["window_maximized"] = sec.getboolean("window_maximized", fallback=False)
                if "quota_mode" in sec:
                    defaults["quota_mode"] = sec.get("quota_mode", "rate_limit")
                if "rate_limit_per_min" in sec:
                    defaults["rate_limit_per_min"] = int(sec.get("rate_limit_per_min", "40"))
                if "recent_events" in sec:
                    raw_rec = sec.get("recent_events", "[]")
                    parsed_rec = json.loads(raw_rec)
                    if isinstance(parsed_rec, list):
                        defaults["recent_events"] = [str(x) for x in parsed_rec][:8]
                if "reopen_last_event" in sec:
                    defaults["reopen_last_event"] = sec.getboolean("reopen_last_event", fallback=False)
                if "event_model_modes" in sec:
                    raw_modes = sec.get("event_model_modes", "{}")
                    parsed_modes = json.loads(raw_modes)
                    if isinstance(parsed_modes, dict):
                        defaults["event_model_modes"] = {str(k): str(v) for k, v in parsed_modes.items()}
            return defaults
        except Exception:
            pass

    if os.path.isfile(target_json):
        try:
            with open(target_json, "r", encoding="utf-8") as f:
                defaults.update(json.load(f))
        except Exception:
            pass
    return defaults


def save_ui_settings(settings: Dict[str, Any], custom_path: Optional[str] = None) -> None:
    """Save UI preferences atomically in ui.ini without touching event folders."""
    target_ini = custom_path if (custom_path and custom_path.endswith(".ini")) else default_ini_path()
    os.makedirs(os.path.dirname(os.path.abspath(target_ini)), exist_ok=True)

    recent_list = settings.get("recent_events")
    if not isinstance(recent_list, list):
        recent_list = []
    modes_dict = settings.get("event_model_modes")
    if not isinstance(modes_dict, dict):
        modes_dict = {}

    config = configparser.ConfigParser()
    config["Display"] = {
        "theme": str(settings.get("theme", "system")),
        "text_scale": str(settings.get("text_scale", 1.0)),
        "table_density": str(settings.get("table_density", "comfortable")),
        "window_width": str(settings.get("window_width", 1220)),
        "window_height": str(settings.get("window_height", 780)),
        "window_x": str(settings.get("window_x", -1)),
        "window_y": str(settings.get("window_y", -1)),
        "window_maximized": str(bool(settings.get("window_maximized", False))),
        "quota_mode": str(settings.get("quota_mode", "rate_limit")),
        "rate_limit_per_min": str(settings.get("rate_limit_per_min", 40)),
        "recent_events": json.dumps([str(x) for x in recent_list[:8]]),
        "reopen_last_event": str(bool(settings.get("reopen_last_event", False))),
        "event_model_modes": json.dumps({str(k): str(v) for k, v in modes_dict.items()}),
    }

    tmp_path = f"{target_ini}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        config.write(f)
    os.replace(tmp_path, target_ini)
