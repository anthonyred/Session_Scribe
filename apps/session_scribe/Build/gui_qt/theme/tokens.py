"""
gui_qt/theme/tokens.py

Single source of truth for Qt design tokens.
- Reuses PALETTE_LIGHT and PALETTE_GRAPHITE directly from gui.theme (never duplicates hex tables).
- Self-contained WCAG contrast helpers (no dependency on legacy gui.qt).
- 4/8 px spacing scale, Segoe UI Variable / Segoe UI type scale, consistent radii, 120-180 ms motion.
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

# Reuse colour tables directly from the production Tk theme module (no Tk root created on import)
from gui.theme import PALETTE_GRAPHITE, PALETTE_LIGHT


def hex_to_rgb(hex_code: str) -> Tuple[float, float, float]:
    h = hex_code.lstrip("#")
    return tuple(int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]


def relative_luminance(rgb: Tuple[float, float, float]) -> float:
    def channel_lum(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel_lum(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(hex1: str, hex2: str) -> float:
    l1 = relative_luminance(hex_to_rgb(hex1))
    l2 = relative_luminance(hex_to_rgb(hex2))
    lighter = max(l1, l2)
    darker = min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)

# 4 / 8 px spacing scale
SPACE = {
    "xs": 4,
    "sm": 8,
    "md": 12,
    "lg": 16,
    "xl": 24,
    "xxl": 32,
}

# Consistent corner radii
RADIUS = {
    "input": 6,
    "button": 6,
    "badge": 10,
    "card": 10,
    "banner": 8,
    "toast": 8,
}

# System font family (zero external downloads)
FONT_FAMILY_PRIMARY = "Segoe UI Variable Text, Segoe UI Variable, Segoe UI, sans-serif"
FONT_FAMILY_DISPLAY = "Segoe UI Variable Display, Segoe UI Variable, Segoe UI, sans-serif"
FONT_FAMILY_CODE = "Consolas, Cascadia Mono, monospace"

# Base point sizes at 100% text scale
TYPE_SCALE_PT = {
    "title": 18.0,
    "section": 12.5,
    "body": 10.0,
    "label": 9.5,
    "caption": 8.5,
    "code": 9.5,
}

TEXT_SCALE_MIN = 0.85
TEXT_SCALE_MAX = 1.50
TEXT_SCALE_DEFAULT = 1.00

# Subtle non-blocking animation durations (ms)
MOTION = {
    "fast_ms": 120,
    "normal_ms": 150,
    "slow_ms": 180,
}

# Derived semantic additions on top of gui.theme palettes
def get_palette(mode: str) -> Dict[str, Any]:
    """Return a normalized palette dict for 'light' or 'dark'."""
    src = PALETTE_GRAPHITE if mode == "dark" else PALETTE_LIGHT
    is_dark = mode == "dark"
    return {
        "mode": "dark" if is_dark else "light",
        "app_bg": src["app_bg"],
        "card_bg": src["card_bg"],
        "input_bg": src["input_bg"],
        "input_border": src["input_border"],
        "border": src["border"],
        "border_focus": src["border_focus"],
        "header_band": src["header_band"],
        "title_text": src["title_text"],
        "subtitle_text": src["subtitle_text"],
        "text_primary": src["text_primary"],
        "text_secondary": src["text_secondary"],
        "text_muted": src["text_muted"],
        "placeholder": src["placeholder"],
        "primary_btn": src["primary_btn"],
        "primary_btn_hover": src["primary_btn_hover"],
        "primary_btn_pressed": "#005A9E" if is_dark else "#1E3A8A",
        "danger_bg": "#DC2626" if is_dark else "#B91C1C",
        "danger_hover": "#EF4444" if is_dark else "#991B1B",
        "danger_pressed": "#B91C1C" if is_dark else "#7F1D1D",
        "btn_border": src["btn_border"],
        "disabled_bg": src["disabled_bg"],
        "disabled_fg": src["disabled_fg"],
        "readonly_bg": src["readonly_bg"],
        "tab_unselected_bg": src["tab_unselected_bg"],
        "tab_unselected_fg": src["tab_unselected_fg"],
        "tab_selected_bg": src["tab_selected_bg"],
        "tab_selected_fg": src["tab_selected_fg"],
        "tab_underline": src["tab_underline"],
        "table_header_bg": src["table_header_bg"],
        "row_even": src["row_even"],
        "row_odd": src["row_odd"],
        "row_hover": "#2E2E33" if is_dark else "#EFF6FF",
        "row_sel_bg": src["row_sel_bg"],
        "row_sel_fg": src["row_sel_fg"],
        "scroll_track": src["scroll_track"],
        "scroll_thumb": src["scroll_thumb"],
        "scroll_active": src["scroll_active"],
        "info_fg": src["info_fg"],
        "success_fg": src["success_fg"],
        "warning_fg": src["warning_fg"],
        "error_fg": src["error_fg"],
        "msg_themes": src["msg_themes"],
    }


def verify_palette_contrasts(mode: str) -> Dict[str, Dict[str, Any]]:
    """Verify key foreground/background token pairs against WCAG AA (>= 4.5:1)."""
    p = get_palette(mode)
    pairs = {
        "primary_on_card": (p["text_primary"], p["card_bg"]),
        "secondary_on_card": (p["text_secondary"], p["card_bg"]),
        "primary_on_app": (p["text_primary"], p["app_bg"]),
        "placeholder_on_input": (p["placeholder"], p["input_bg"]),
        "white_on_primary_btn": ("#FFFFFF", p["primary_btn"]),
        "white_on_danger_btn": ("#FFFFFF", p["danger_bg"]),
        "selected_row": (p["row_sel_fg"], p["row_sel_bg"]),
        "tab_selected": (p["tab_selected_fg"], p["tab_selected_bg"]),
        "tab_unselected": (p["tab_unselected_fg"], p["tab_unselected_bg"]),
        "info_banner": (p["msg_themes"]["info"]["fg"], p["msg_themes"]["info"]["bg"]),
        "warn_banner": (p["msg_themes"]["warning"]["fg"], p["msg_themes"]["warning"]["bg"]),
        "error_banner": (p["msg_themes"]["error"]["fg"], p["msg_themes"]["error"]["bg"]),
        "success_banner": (p["msg_themes"]["success"]["fg"], p["msg_themes"]["success"]["bg"]),
    }
    results: Dict[str, Dict[str, Any]] = {}
    for name, (fg, bg) in pairs.items():
        ratio = contrast_ratio(fg, bg)
        results[name] = {
            "fg": fg,
            "bg": bg,
            "ratio": round(ratio, 2),
            "passed": ratio >= 4.5,
        }
    return results


__all__ = [
    "FONT_FAMILY_CODE",
    "FONT_FAMILY_DISPLAY",
    "FONT_FAMILY_PRIMARY",
    "MOTION",
    "RADIUS",
    "SPACE",
    "TEXT_SCALE_DEFAULT",
    "TEXT_SCALE_MAX",
    "TEXT_SCALE_MIN",
    "TYPE_SCALE_PT",
    "contrast_ratio",
    "get_palette",
    "hex_to_rgb",
    "relative_luminance",
    "verify_palette_contrasts",
]
