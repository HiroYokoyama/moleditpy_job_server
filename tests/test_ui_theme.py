"""Background color token derivation and Qt palette/stylesheet generation."""

import pytest

from job_server.ui.theme import (
    build_palette,
    build_stylesheet,
    contrast_ratio,
    derive_background_tokens,
)


@pytest.mark.parametrize(
    "background",
    [
        "#ffffff",
        "#f4f6f5",
        "#dceefb",
        "#e6f4ea",
        "#fff3e0",
        "#757575",
        "#2563eb",
        "#126958",
        "#1e293b",
        "#162238",
        "#0f172a",
        "#000000",
    ],
)
def test_derived_tokens_keep_chosen_window_color_and_wcag_text_contrast(background):
    tokens = derive_background_tokens(background)
    assert tokens["window"] == background
    assert contrast_ratio(tokens["window"], tokens["text"]) >= 4.5
    assert contrast_ratio(tokens["card"], tokens["text"]) >= 4.5
    assert contrast_ratio(tokens["base"], tokens["text"]) >= 4.5


def test_light_and_dark_backgrounds_pick_matching_polarity():
    light = derive_background_tokens("#e3f2fd")
    dark = derive_background_tokens("#162336")
    assert light["dark"] is False
    assert dark["dark"] is True


def test_build_palette_and_stylesheet_apply_window_and_base_colors():
    pytest.importorskip("PySide6")
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QApplication

    _app = QApplication.instance() or QApplication([])
    tokens = derive_background_tokens("#1b2a41")
    palette = build_palette(tokens)
    assert palette.color(QPalette.ColorGroup.Active, QPalette.ColorRole.Window).name() == "#1b2a41"
    assert (
        palette.color(QPalette.ColorGroup.Active, QPalette.ColorRole.WindowText).name()
        == tokens["text"]
    )
    sheet = build_stylesheet(tokens)
    assert "background-color: #1b2a41;" in sheet
    assert f"background-color: {tokens['card']};" in sheet
