"""
gui_qt/theme/qss.py

Generates the complete Qt Style Sheet (QSS) from design tokens.
Covers hover, pressed, focus-ring, and disabled states on every control.
"""

from __future__ import annotations

from typing import Any, Dict

from .tokens import (
    FONT_FAMILY_CODE,
    FONT_FAMILY_DISPLAY,
    FONT_FAMILY_PRIMARY,
    RADIUS,
    SPACE,
    TYPE_SCALE_PT,
    get_palette,
)


def _pt(base: float, scale: float) -> str:
    return f"{max(7.0, round(base * scale, 1))}pt"


def build_qss(mode: str = "light", text_scale: float = 1.0) -> str:
    p: Dict[str, Any] = get_palette(mode)
    s = max(0.85, min(1.50, float(text_scale)))
    mt = p["msg_themes"]
    btn_hover_secondary = "#323236" if mode == "dark" else "#F1F5F9"
    btn_pressed_secondary = "#3B3B40" if mode == "dark" else "#E2E8F0"

    return f"""
/* Global */
QWidget {{
    font-family: {FONT_FAMILY_PRIMARY};
    font-size: {_pt(TYPE_SCALE_PT['body'], s)};
    color: {p['text_primary']};
    background-color: transparent;
}}

QMainWindow, QDialog {{
    background-color: {p['app_bg']};
    color: {p['text_primary']};
}}

/* Menu Bar & Menus */
QMenuBar {{
    background-color: {p['card_bg']};
    color: {p['text_primary']};
    border-bottom: 1px solid {p['border']};
    padding: 2px {SPACE['sm']}px;
}}
QMenuBar::item {{
    padding: {SPACE['xs']}px {SPACE['sm']}px;
    border-radius: 4px;
}}
QMenuBar::item:selected {{
    background-color: {p['row_hover']};
}}
QMenu {{
    background-color: {p['card_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['border']};
    padding: {SPACE['xs']}px;
}}
QMenu::item {{
    padding: {SPACE['xs'] + 2}px {SPACE['lg']}px;
    border-radius: 4px;
}}
QMenu::item:selected {{
    background-color: {p['row_sel_bg']};
    color: {p['row_sel_fg']};
}}

/* Status Bar */
QStatusBar {{
    background-color: {p['card_bg']};
    color: {p['text_secondary']};
    border-top: 1px solid {p['border']};
    font-size: {_pt(TYPE_SCALE_PT['caption'], s)};
    padding: 2px {SPACE['sm']}px;
}}

/* Top Tab Bar (QTabWidget) */
QTabWidget::pane {{
    border: none;
    background-color: {p['app_bg']};
}}
QTabBar {{
    background-color: {p['card_bg']};
    border-bottom: 1px solid {p['border']};
}}
QTabBar::tab {{
    background-color: transparent;
    color: {p['tab_unselected_fg']};
    padding: {SPACE['sm']}px {SPACE['md']}px;
    margin-right: 2px;
    border: none;
    border-bottom: 3px solid transparent;
    font-weight: 500;
}}
QTabBar::tab:hover {{
    background-color: {p['row_hover']};
}}
QTabBar::tab:selected {{
    color: {p['tab_selected_fg']};
    border-bottom: 3px solid {p['tab_underline']};
    font-weight: 600;
}}
QTabBar::tab:focus {{
    outline: none;
    background-color: {p['row_hover']};
    border-bottom: 3px solid {p['tab_underline']};
}}

/* Segmented Control (clearly visible selected state) */
QPushButton[ssRole="seg"] {{
    background-color: {p['card_bg']};
    color: {p['text_secondary']};
    border: 1px solid {p['btn_border']};
    border-radius: 6px;
    padding: {SPACE['xs'] + 1}px {SPACE['md'] + 4}px;
    font-weight: 500;
    min-height: 22px;
    min-width: 72px;
}}
QPushButton[ssRole="seg"]:hover {{
    background-color: {btn_hover_secondary};
    color: {p['text_primary']};
}}
QPushButton[ssRole="seg"]:checked {{
    background-color: {p['primary_btn']};
    color: #FFFFFF;
    border: 1px solid {p['primary_btn']};
    font-weight: 600;
}}
QPushButton[ssRole="seg"]:focus {{
    border: 2px solid {p['border_focus']};
    padding: {SPACE['xs']}px {SPACE['md'] + 3}px;
}}
QPushButton[ssRole="seg"]:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['border']};
}}

/* Card */
QFrame[ssRole="card"] {{
    background-color: {p['card_bg']};
    border: 1px solid {p['border']};
    border-radius: {RADIUS['card']}px;
}}

/* Typography roles */
QLabel[ssRole="pageTitle"] {{
    font-family: {FONT_FAMILY_DISPLAY};
    font-size: {_pt(TYPE_SCALE_PT['title'], s)};
    font-weight: 600;
    color: {p['text_primary']};
}}
QLabel[ssRole="sectionTitle"] {{
    font-size: {_pt(TYPE_SCALE_PT['section'], s)};
    font-weight: 600;
    color: {p['text_primary']};
}}
QLabel[ssRole="fieldLabel"] {{
    font-size: {_pt(TYPE_SCALE_PT['label'], s)};
    font-weight: 600;
    color: {p['text_secondary']};
}}
QLabel[ssRole="hint"] {{
    font-size: {_pt(TYPE_SCALE_PT['caption'], s)};
    color: {p['text_muted']};
}}
QLabel[ssRole="errorText"] {{
    font-size: {_pt(TYPE_SCALE_PT['caption'], s)};
    color: {p['error_fg']};
    font-weight: 500;
}}
QLabel[ssRole="muted"] {{
    color: {p['text_secondary']};
}}
QLabel[ssRole="code"] {{
    font-family: {FONT_FAMILY_CODE};
    font-size: {_pt(TYPE_SCALE_PT['code'], s)};
}}

/* Buttons */
QPushButton {{
    border-radius: {RADIUS['button']}px;
    padding: {SPACE['xs'] + 2}px {SPACE['md'] + 2}px;
    font-weight: 600;
    min-height: 20px;
}}
QPushButton:focus {{
    border: 2px solid {p['border_focus']};
}}

QPushButton[ssRole="primary"] {{
    background-color: {p['primary_btn']};
    color: #FFFFFF;
    border: 1px solid {p['primary_btn']};
}}
QPushButton[ssRole="primary"]:hover {{
    background-color: {p['primary_btn_hover']};
    border-color: {p['primary_btn_hover']};
}}
QPushButton[ssRole="primary"]:pressed {{
    background-color: {p['primary_btn_pressed']};
}}
QPushButton[ssRole="primary"]:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['border']};
}}

QPushButton[ssRole="secondary"] {{
    background-color: {p['card_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['btn_border']};
}}
QPushButton[ssRole="secondary"]:hover {{
    background-color: {btn_hover_secondary};
}}
QPushButton[ssRole="secondary"]:pressed {{
    background-color: {btn_pressed_secondary};
}}
QPushButton[ssRole="secondary"]:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['border']};
}}

QPushButton[ssRole="danger"] {{
    background-color: {p['danger_bg']};
    color: #FFFFFF;
    border: 1px solid {p['danger_bg']};
}}
QPushButton[ssRole="danger"]:hover {{
    background-color: {p['danger_hover']};
    border-color: {p['danger_hover']};
}}
QPushButton[ssRole="danger"]:pressed {{
    background-color: {p['danger_pressed']};
}}
QPushButton[ssRole="danger"]:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['border']};
}}

/* Inputs */
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit {{
    background-color: {p['input_bg']};
    color: {p['text_primary']};
    border: 1px solid {p['input_border']};
    border-radius: {RADIUS['input']}px;
    padding: 5px {SPACE['sm']}px;
    min-height: {int(round(22 * s))}px;
    selection-background-color: {p['row_sel_bg']};
    selection-color: {p['row_sel_fg']};
}}
QScrollArea, QScrollArea > QWidget > QWidget {{
    background-color: {p['app_bg']};
    border: none;
}}
QSpinBox QLineEdit, QDoubleSpinBox QLineEdit {{
    border: none;
    background: transparent;
    padding: 0px;
    min-height: 0px;
}}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {{
    border-color: {p['btn_border']};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border: 2px solid {p['border_focus']};
    padding: 4px {SPACE['sm'] - 1}px;
}}
QLineEdit[ssInvalid="true"] {{
    border: 2px solid {p['error_fg']};
}}
QLineEdit:disabled, QComboBox:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
}}

/* Banner */
QFrame[ssRole="banner-info"] {{
    background-color: {mt['info']['bg']};
    border: 1px solid {mt['info']['bar']};
    border-left: 4px solid {mt['info']['bar']};
    border-radius: {RADIUS['banner']}px;
}}
QFrame[ssRole="banner-info"] QLabel {{ color: {mt['info']['fg']}; }}

QFrame[ssRole="banner-warn"] {{
    background-color: {mt['warning']['bg']};
    border: 1px solid {mt['warning']['bar']};
    border-left: 4px solid {mt['warning']['bar']};
    border-radius: {RADIUS['banner']}px;
}}
QFrame[ssRole="banner-warn"] QLabel {{ color: {mt['warning']['fg']}; }}

QFrame[ssRole="banner-error"] {{
    background-color: {mt['error']['bg']};
    border: 1px solid {mt['error']['bar']};
    border-left: 4px solid {mt['error']['bar']};
    border-radius: {RADIUS['banner']}px;
}}
QFrame[ssRole="banner-error"] QLabel {{ color: {mt['error']['fg']}; }}

QFrame[ssRole="banner-success"] {{
    background-color: {mt['success']['bg']};
    border: 1px solid {mt['success']['bar']};
    border-left: 4px solid {mt['success']['bar']};
    border-radius: {RADIUS['banner']}px;
}}
QFrame[ssRole="banner-success"] QLabel {{ color: {mt['success']['fg']}; }}

/* Badge */
QLabel[ssRole="badge-info"] {{
    background-color: {mt['info']['bg']};
    color: {mt['info']['fg']};
    border: 1px solid {mt['info']['bar']};
    border-radius: {RADIUS['badge']}px;
    padding: 2px {SPACE['sm']}px;
    font-size: {_pt(TYPE_SCALE_PT['caption'], s)};
    font-weight: 600;
}}
QLabel[ssRole="badge-warn"] {{
    background-color: {mt['warning']['bg']};
    color: {mt['warning']['fg']};
    border: 1px solid {mt['warning']['bar']};
    border-radius: {RADIUS['badge']}px;
    padding: 2px {SPACE['sm']}px;
    font-size: {_pt(TYPE_SCALE_PT['caption'], s)};
    font-weight: 600;
}}
QLabel[ssRole="badge-error"] {{
    background-color: {mt['error']['bg']};
    color: {mt['error']['fg']};
    border: 1px solid {mt['error']['bar']};
    border-radius: {RADIUS['badge']}px;
    padding: 2px {SPACE['sm']}px;
    font-size: {_pt(TYPE_SCALE_PT['caption'], s)};
    font-weight: 600;
}}
QLabel[ssRole="badge-success"] {{
    background-color: {mt['success']['bg']};
    color: {mt['success']['fg']};
    border: 1px solid {mt['success']['bar']};
    border-radius: {RADIUS['badge']}px;
    padding: 2px {SPACE['sm']}px;
    font-size: {_pt(TYPE_SCALE_PT['caption'], s)};
    font-weight: 600;
}}
QLabel[ssRole="badge-neutral"] {{
    background-color: {p['disabled_bg']};
    color: {p['text_secondary']};
    border: 1px solid {p['border']};
    border-radius: {RADIUS['badge']}px;
    padding: 2px {SPACE['sm']}px;
    font-size: {_pt(TYPE_SCALE_PT['caption'], s)};
    font-weight: 600;
}}

/* Progress Bar */
QProgressBar {{
    background-color: {p['disabled_bg']};
    border: none;
    border-radius: 4px;
    min-height: 8px;
    max-height: 8px;
    text-align: center;
}}
QProgressBar::chunk {{
    background-color: {p['primary_btn']};
    border-radius: 4px;
}}

/* Table View (virtualized QAbstractTableModel) — continuous soft-accent selected row */
QTableView {{
    background-color: {p['row_even']};
    alternate-background-color: {p['row_odd']};
    color: {p['text_primary']};
    border: 1px solid {p['border']};
    border-radius: {RADIUS['input']}px;
    gridline-color: transparent;
    outline: 0;
    selection-background-color: {p['row_sel_bg']};
    selection-color: {p['row_sel_fg']};
}}
QTableView::item {{
    padding: 4px {SPACE['sm']}px;
    border: none;
    border-bottom: 1px solid {p['border']};
}}
QTableView::item:hover {{
    background-color: {p['row_hover']};
}}
QTableView::item:selected {{
    background-color: {p['row_sel_bg']};
    color: {p['row_sel_fg']};
    border: none;
}}
QTableView::item:selected:hover {{
    background-color: {p['row_sel_bg']};
    color: {p['row_sel_fg']};
}}
QTableView::item:focus {{
    border: none;
    outline: 0;
}}
QHeaderView::section {{
    background-color: {p['table_header_bg']};
    color: {p['text_primary']};
    font-weight: 600;
    border: none;
    border-bottom: 1px solid {p['border']};
    border-right: 1px solid {p['border']};
    padding: {SPACE['xs'] + 2}px {SPACE['sm']}px;
}}

/* Toast */
QFrame[ssRole="toast"] {{
    background-color: {p['header_band']};
    color: {p['title_text']};
    border: 1px solid {p['border']};
    border-radius: {RADIUS['toast']}px;
}}
QFrame[ssRole="toast"] QLabel {{
    color: {p['title_text']};
    font-weight: 500;
}}

/* Scroll Area & Scrollbars */
QScrollArea {{
    border: none;
    background-color: transparent;
}}
QScrollBar:vertical {{
    background: {p['scroll_track']};
    width: 12px;
    margin: 0px;
}}
QScrollBar::handle:vertical {{
    background: {p['scroll_thumb']};
    min-height: 28px;
    border-radius: 6px;
    margin: 2px;
}}
QScrollBar::handle:vertical:hover {{
    background: {p['scroll_active']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px;
}}
QScrollBar:horizontal {{
    background: {p['scroll_track']};
    height: 12px;
    margin: 0px;
}}
QScrollBar::handle:horizontal {{
    background: {p['scroll_thumb']};
    min-width: 28px;
    border-radius: 6px;
    margin: 2px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {p['scroll_active']};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0px;
}}
"""
