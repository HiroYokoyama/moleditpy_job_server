"""A CA is retired for a new `.local` name only once that name is saved."""

from dataclasses import replace

import pytest


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from job_server import tls
    from job_server.settings import Settings
    from job_server.ui import dashboard as module

    app = QApplication.instance() or QApplication([])
    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(config)
    dialog = module.Dashboard(config=config)
    dialog.timer.stop()
    dialog.lan_tls.setChecked(True)
    monkeypatch.setattr(
        dialog,
        "_network_preview",
        lambda: replace(
            dialog.settings,
            lan_tls=True,
            lan_bind_address="192.168.1.20",
            lan_hostname="myhost.local",
        ),
    )
    monkeypatch.setattr(tls, "needs_new_ca", lambda settings: True)
    monkeypatch.setattr(
        module.QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
    )
    dialog.events = []
    monkeypatch.setattr(tls, "retire_ca", lambda settings: dialog.events.append("retire"))
    yield dialog
    dialog.close()
    app.processEvents()


def test_the_ca_is_retired_after_the_settings_are_saved(dashboard, monkeypatch):
    from job_server.settings import Settings

    save = Settings.save

    def saving(self, path):
        dashboard.events.append("save")
        return save(self, path)

    monkeypatch.setattr(Settings, "save", saving)
    assert dashboard.save_settings()
    assert dashboard.events == ["save", "retire"]
    assert dashboard.settings.lan_hostname == "myhost.local"


def test_a_failed_save_keeps_the_ca(dashboard, monkeypatch):
    from job_server.settings import Settings

    def failing(self, path):
        raise OSError("disk full")

    monkeypatch.setattr(Settings, "save", failing)
    assert not dashboard.save_settings()
    assert dashboard.events == []
    assert "disk full" in dashboard.message.text()
