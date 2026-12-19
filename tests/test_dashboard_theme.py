"""Background color picker and reset controls in the Qt GUI dashboard."""

import pytest


@pytest.fixture
def dashboard(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    app = QApplication.instance() or QApplication([])
    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path), description="Cluster head").save(config)
    dialog = Dashboard(config=config)
    dialog.timer.stop()
    yield dialog
    dialog.close()
    app.processEvents()


def test_default_dashboard_starts_with_reset_disabled(dashboard):
    assert dashboard.theme_color_label.text() == "Default"
    assert not dashboard.reset_theme_button.isEnabled()
    assert not dashboard.reset_theme_color_action.isEnabled()
    assert dashboard.styleSheet() == ""


def test_choosing_and_resetting_background_color_updates_palette_and_persists(
    dashboard, monkeypatch
):
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QDialog
    from job_server.settings import Settings
    from job_server.ui import dashboard as module

    class AcceptedColorDialog:
        def __init__(self, initial, parent=None):
            self.initial = initial
            self._live = None

            class _Signal:
                def connect(_, cb):
                    self._live = cb

            self.currentColorChanged = _Signal()

        def setWindowTitle(self, _title):
            pass

        def exec(self):
            self._live(QColor("#e3f2fd"))
            return QDialog.DialogCode.Accepted

        def selectedColor(self):
            return QColor("#1b2a41")

    monkeypatch.setattr(module, "QColorDialog", AcceptedColorDialog)
    dashboard.choose_theme_button.click()

    assert dashboard.theme_color_label.text() == "#1b2a41"
    assert dashboard.reset_theme_button.isEnabled()
    assert dashboard.reset_theme_color_action.isEnabled()
    assert "background-color: #1b2a41;" in dashboard.styleSheet()
    assert (
        dashboard.palette().color(QPalette.ColorGroup.Active, QPalette.ColorRole.Window).name()
        == "#1b2a41"
    )
    assert Settings.load(dashboard.config).theme_color == "#1b2a41"

    dashboard.reset_theme_button.click()
    assert dashboard.theme_color_label.text() == "Default"
    assert not dashboard.reset_theme_button.isEnabled()
    assert not dashboard.reset_theme_color_action.isEnabled()
    assert dashboard.styleSheet() == ""
    assert Settings.load(dashboard.config).theme_color == ""


def test_cancelling_color_picker_restores_previous_background(dashboard, monkeypatch):
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QDialog
    from job_server.ui import dashboard as module

    dashboard.set_theme_color("#dceefb")

    class CancelledColorDialog:
        def __init__(self, initial, parent=None):
            self._live = None

            class _Signal:
                def connect(_, cb):
                    self._live = cb

            self.currentColorChanged = _Signal()

        def setWindowTitle(self, _title):
            pass

        def exec(self):
            self._live(QColor("#1a1a2e"))
            assert "background-color: #1a1a2e;" in dashboard.styleSheet()
            return QDialog.DialogCode.Rejected

        def selectedColor(self):
            return QColor()

    monkeypatch.setattr(module, "QColorDialog", CancelledColorDialog)
    dashboard.theme_color_action.trigger()
    assert dashboard.theme_color_label.text() == "#dceefb"
    assert "background-color: #dceefb;" in dashboard.styleSheet()


def test_reopening_dashboard_restores_saved_background_and_needs_no_daemon_restart(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    app = QApplication.instance() or QApplication([])
    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path), theme_color="#eaf4ef").save(config)
    dialog = Dashboard(config=config)
    dialog.timer.stop()
    try:
        assert dialog.theme_color_label.text() == "#eaf4ef"
        assert "background-color: #eaf4ef;" in dialog.styleSheet()
        dialog._theme_color = "#fff3e0"
        assert dialog.save_settings()
        assert not dialog._unapplied
        assert Settings.load(config).theme_color == "#fff3e0"
    finally:
        dialog.close()
        app.processEvents()
