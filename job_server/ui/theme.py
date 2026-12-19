"""Background color palette and scoped stylesheet for the Job Server dashboard.

Only the dashboard window (and dialogs parented to it) receives the custom
palette and stylesheet, so running inside MoleditPy never recolors the host
application. Resetting restores the initial palette and clears the stylesheet.
"""

from __future__ import annotations

from ..settings import normalize_theme_color


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    normalized = normalize_theme_color(color)
    if not normalized:
        raise ValueError("Expected a non-empty #RRGGBB color")
    return (
        int(normalized[1:3], 16),
        int(normalized[3:5], 16),
        int(normalized[5:7], 16),
    )


def _rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    r, g, b = (max(0, min(255, int(round(channel)))) for channel in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def _mix(first: str, second: str, weight: float) -> str:
    """Blend *first* toward *second* by *weight* (0.0 keeps *first*, 1.0 gives *second*)."""
    r1, g1, b1 = _hex_to_rgb(first)
    r2, g2, b2 = _hex_to_rgb(second)
    w = max(0.0, min(1.0, float(weight)))
    return _rgb_to_hex(
        (
            r1 * (1.0 - w) + r2 * w,
            g1 * (1.0 - w) + g2 * w,
            b1 * (1.0 - w) + b2 * w,
        )
    )


def relative_luminance(color: str) -> float:
    """WCAG 2.1 relative luminance (0.0 for black, 1.0 for white)."""
    channels = []
    for value in _hex_to_rgb(color):
        srgb = value / 255.0
        channels.append(srgb / 12.92 if srgb <= 0.04045 else ((srgb + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast_ratio(first: str, second: str) -> float:
    """WCAG 2.1 contrast ratio (>= 1.0) between two #RRGGBB colors."""
    l1, l2 = relative_luminance(first), relative_luminance(second)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def derive_background_tokens(color: str) -> dict[str, str | bool]:
    """Derive readable surface, border and text tokens from a chosen background color."""
    window = normalize_theme_color(color)
    if not window:
        raise ValueError("Expected a non-empty #RRGGBB color")
    lum = relative_luminance(window)
    dark_candidate = "#121820" if lum >= 0.26 else "#000000"
    light_candidate = "#f4f7fb" if lum <= 0.10 else "#ffffff"
    dark = contrast_ratio(window, light_candidate) > contrast_ratio(window, dark_candidate)
    text = light_candidate if dark else dark_candidate
    if dark:
        shade_target = "#ffffff" if lum <= 0.08 else "#000000"
        card = _mix(window, shade_target, 0.07 if lum <= 0.08 else 0.14)
        base = _mix(window, shade_target, 0.12 if lum <= 0.08 else 0.22)
        alt_base = _mix(window, shade_target, 0.08 if lum <= 0.08 else 0.17)
        button = _mix(window, shade_target, 0.13 if lum <= 0.08 else 0.18)
        button_hover = _mix(window, shade_target, 0.21 if lum <= 0.08 else 0.28)
        tab_inactive = _mix(window, "#000000", 0.18)
        muted = _mix(text, window, 0.30)
        disabled = _mix(text, window, 0.50)
        border = _mix(text, window, 0.68)
        selection = "#3b82f6"
        selection_bg = "rgba(59, 130, 246, 0.32)"
    else:
        card = _mix(window, "#ffffff", 0.45)
        base = _mix(window, "#ffffff", 0.76)
        alt_base = _mix(window, "#ffffff", 0.58)
        button = _mix(window, "#ffffff", 0.64)
        button_hover = _mix(window, "#ffffff", 0.84)
        tab_inactive = _mix(window, "#000000", 0.07)
        muted = _mix(text, window, 0.38)
        disabled = _mix(text, window, 0.55)
        border = _mix(text, window, 0.72)
        selection = "#2563eb"
        selection_bg = "rgba(37, 99, 235, 0.22)"
    return {
        "dark": dark,
        "window": window,
        "card": card,
        "base": base,
        "alt_base": alt_base,
        "button": button,
        "button_hover": button_hover,
        "tab_inactive": tab_inactive,
        "text": text,
        "muted": muted,
        "disabled": disabled,
        "border": border,
        "selection": selection,
        "selection_bg": selection_bg,
    }


def build_palette(tokens: dict[str, str | bool], base_palette=None):
    """Build a QPalette matching *tokens* for custom-painted widgets and labels."""
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication

    palette = QPalette(base_palette if base_palette is not None else QApplication.palette())
    window = QColor(str(tokens["window"]))
    base = QColor(str(tokens["base"]))
    alt_base = QColor(str(tokens["alt_base"]))
    button = QColor(str(tokens["button"]))
    text = QColor(str(tokens["text"]))
    muted = QColor(str(tokens["muted"]))
    disabled = QColor(str(tokens["disabled"]))
    border = QColor(str(tokens["border"]))
    selection = QColor(str(tokens["selection"]))
    highlighted_text = QColor("#ffffff")

    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        palette.setColor(group, QPalette.ColorRole.Window, window)
        palette.setColor(group, QPalette.ColorRole.WindowText, text)
        palette.setColor(group, QPalette.ColorRole.Base, base)
        palette.setColor(group, QPalette.ColorRole.AlternateBase, alt_base)
        palette.setColor(group, QPalette.ColorRole.Text, text)
        palette.setColor(group, QPalette.ColorRole.Button, button)
        palette.setColor(group, QPalette.ColorRole.ButtonText, text)
        palette.setColor(group, QPalette.ColorRole.PlaceholderText, muted)
        palette.setColor(group, QPalette.ColorRole.Mid, border)
        palette.setColor(group, QPalette.ColorRole.Highlight, selection)
        palette.setColor(group, QPalette.ColorRole.HighlightedText, highlighted_text)
        palette.setColor(group, QPalette.ColorRole.ToolTipBase, base)
        palette.setColor(group, QPalette.ColorRole.ToolTipText, text)

    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Window, window)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, window)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button, button)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.PlaceholderText, disabled)
    return palette


def build_stylesheet(tokens: dict[str, str | bool]) -> str:
    """Build a scoped Qt stylesheet so Windows Vista native controls respect the background."""
    w = tokens["window"]
    card = tokens["card"]
    base = tokens["base"]
    alt = tokens["alt_base"]
    btn = tokens["button"]
    btn_hover = tokens["button_hover"]
    tab_off = tokens["tab_inactive"]
    txt = tokens["text"]
    muted = tokens["muted"]
    dis = tokens["disabled"]
    bdr = tokens["border"]
    sel = tokens["selection"]
    sel_bg = tokens["selection_bg"]
    return f"""
QDialog, QScrollArea, QScrollArea > QWidget > QWidget {{
    background-color: {w};
    color: {txt};
}}
QWidget {{
    color: {txt};
}}
QMenuBar {{
    background-color: {w};
    color: {txt};
    border-bottom: 1px solid {bdr};
}}
QMenuBar::item {{
    background: transparent;
    padding: 4px 8px;
}}
QMenuBar::item:selected {{
    background-color: {btn_hover};
    border-radius: 4px;
}}
QMenu {{
    background-color: {base};
    color: {txt};
    border: 1px solid {bdr};
}}
QMenu::item:selected {{
    background-color: {sel_bg};
    color: {txt};
}}
QMenu::item:disabled {{
    color: {dis};
}}
QTabWidget::pane {{
    background-color: {w};
    border: 1px solid {bdr};
    border-radius: 6px;
}}
QTabBar::tab {{
    background-color: {tab_off};
    color: {muted};
    border: 1px solid {bdr};
    border-bottom: none;
    border-top-left-radius: 5px;
    border-top-right-radius: 5px;
    padding: 6px 14px;
    margin-right: 2px;
}}
QTabBar::tab:selected {{
    background-color: {w};
    color: {txt};
    font-weight: 600;
}}
QTabBar::tab:hover:!selected {{
    background-color: {btn};
    color: {txt};
}}
QGroupBox {{
    background-color: {card};
    border: 1px solid {bdr};
    border-radius: 7px;
    margin-top: 10px;
    padding-top: 8px;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 5px;
    color: {muted};
}}
QPushButton, QToolButton {{
    background-color: {btn};
    color: {txt};
    border: 1px solid {bdr};
    border-radius: 5px;
    padding: 4px 10px;
}}
QToolButton {{
    padding: 3px 8px;
}}
QPushButton:hover, QToolButton:hover {{
    background-color: {btn_hover};
    border-color: {sel};
}}
QPushButton:checked, QToolButton:checked {{
    background-color: {sel_bg};
    border-color: {sel};
    color: {txt};
}}
QPushButton:disabled, QToolButton:disabled {{
    color: {dis};
    border-color: {bdr};
}}
QLineEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background-color: {base};
    color: {txt};
    border: 1px solid {bdr};
    border-radius: 4px;
    padding: 3px 6px;
}}
QLineEdit:disabled, QPlainTextEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{
    background-color: {w};
    color: {dis};
}}
QComboBox QAbstractItemView {{
    background-color: {base};
    color: {txt};
    border: 1px solid {bdr};
    selection-background-color: {sel_bg};
    selection-color: {txt};
}}
QTableView, QTableWidget {{
    background-color: {base};
    alternate-background-color: {alt};
    color: {txt};
    gridline-color: {bdr};
    border: 1px solid {bdr};
    border-radius: 6px;
    selection-background-color: {sel_bg};
    selection-color: {txt};
}}
QHeaderView::section {{
    background-color: {btn};
    color: {muted};
    border: none;
    border-bottom: 1px solid {bdr};
    border-right: 1px solid {bdr};
    padding: 4px 8px;
}}
QTableCornerButton::section {{
    background-color: {btn};
    border: none;
}}
QStatusBar {{
    background-color: {w};
    color: {txt};
    border-top: 1px solid {bdr};
}}
"""
