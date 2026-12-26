"""Outdated libraries are reported when the window opens, not when the setup fails."""

import importlib.metadata
import sys

import pytest

from job_server import plugin, runtime
from job_server.settings import Settings


@pytest.fixture
def old_cryptography(monkeypatch):
    real = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: "46.0.5" if name == "cryptography" else real(name),
    )


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(path)
    return path


def test_window_and_server_agree(old_cryptography, config):
    assert runtime.outdated_dependencies()["cryptography"] == "46.0.5"
    assert plugin.missing_dependencies() == []
    assert "cryptography" in plugin.server_outdated(config)
    with pytest.raises(RuntimeError, match="cryptography>=50.0.2"):
        runtime.ensure_secure_dependencies()


def test_library_without_metadata_counts(monkeypatch):
    def version(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", version)
    assert runtime.outdated_dependencies() == dict.fromkeys(runtime.DEPENDENCY_FLOORS)


def test_a_python_of_its_own_is_not_judged(old_cryptography, config):
    Settings(data_dir=str(config.parent), python_executable=sys.executable).save(config)
    assert plugin.server_outdated(config) == {}


def test_unreadable_settings_do_not_hide_it(old_cryptography, config):
    config.write_text("{broken", encoding="utf-8")
    assert "cryptography" in plugin.server_outdated(config)


@pytest.mark.parametrize(
    "platform, python, start",
    [
        ("win32", r"C:\Py\python.exe", r"C:\Py\python.exe -m pip"),
        ("win32", r"C:\My Py\python.exe", r'& "C:\My Py\python.exe" -m pip'),
        ("linux", "/my py/python", '"/my py/python" -m pip'),
    ],
)
def test_command_uses_this_python(monkeypatch, platform, python, start):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "executable", python)
    command = plugin.pip_command(["cryptography"])
    assert command == start + ' install --upgrade "cryptography>=50.0.2"'


@pytest.mark.parametrize(
    "label, opens", [("Copy Command", False), ("Open Anyway", True), ("", False)]
)
def test_dialog_choices(monkeypatch, label, opens):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication([])
    app.clipboard().clear()
    shown = []

    def choose(box):
        shown.append(box.text() + box.informativeText())
        button = next((b for b in box.buttons() if b.text() == label), None)
        (button or box.button(QMessageBox.StandardButton.Close)).click()

    monkeypatch.setattr(QMessageBox, "exec", choose)
    assert plugin.outdated_dialog(None, {"cryptography": "46.0.5"}) is opens
    assert "46.0.5 installed, 50.0.2 or later needed" in shown[0]
    copied = "cryptography>=50.0.2" in app.clipboard().text()
    assert copied is (label == "Copy Command")


@pytest.mark.parametrize("anyway", [False, True])
def test_opening_asks_first(monkeypatch, config, anyway):
    asked = []
    monkeypatch.setattr(plugin, "server_outdated", lambda _config: {"cryptography": "46.0.5"})
    monkeypatch.setattr(
        plugin, "outdated_dialog", lambda _parent, found: asked.append(found) or anyway
    )
    assert plugin.may_open(None, config) is anyway
    assert asked == [{"cryptography": "46.0.5"}]


def test_nothing_is_asked_when_all_is_current(monkeypatch, config):
    monkeypatch.setattr(runtime, "outdated_dependencies", dict)
    monkeypatch.setattr(plugin, "outdated_dialog", lambda *_: pytest.fail("asked"))
    assert plugin.may_open(None, config) is True
