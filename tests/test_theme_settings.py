"""The server's theme_color setting: validated hex color reported on /health."""

import json
import sys

import pytest
from fastapi.testclient import TestClient

from job_server.__main__ import main
from job_server.api import create_app
from job_server.settings import Settings, normalize_theme_color


def test_theme_color_defaults_to_empty():
    assert Settings().theme_color == ""


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("   ", ""),
        ("#1E3A5F", "#1e3a5f"),
        (" #2a6fdb ", "#2a6fdb"),
        ("#abc", "#aabbcc"),
        ("#0F8", "#00ff88"),
    ],
)
def test_theme_color_normalizes_hex_codes(raw, expected):
    assert normalize_theme_color(raw) == expected
    assert Settings(theme_color=raw).validate().theme_color == expected


@pytest.mark.parametrize(
    "bad",
    [
        42,
        None,
        "red",
        "123456",
        "#12",
        "#1234",
        "#12345",
        "#1234567",
        "#12345g",
        "#123456; background: red",
    ],
)
def test_theme_color_rejects_non_hex_values(bad):
    with pytest.raises(ValueError, match="theme_color"):
        Settings(theme_color=bad).validate()


def test_theme_color_survives_save_and_load_and_missing_legacy_files(tmp_path):
    path = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path), theme_color="#3B82F6").validate().save(path)
    assert Settings.load(path).theme_color == "#3b82f6"

    saved = json.loads(path.read_text("utf-8"))
    saved.pop("theme_color")
    path.write_text(json.dumps(saved), "utf-8")
    assert Settings.load(path).theme_color == ""


def test_health_reports_theme_color_and_picks_up_live_disk_updates(tmp_path):
    settings = Settings(data_dir=str(tmp_path), cpus=2, memory_mb=1024, theme_color="#1d4ed8")
    with TestClient(create_app(settings, dispatch=False)) as client:
        assert client.get("/api/v1/health").json()["theme_color"] == "#1d4ed8"
        # Updating settings.json on disk updates /health without restarting the daemon.
        config = tmp_path / "settings.json"
        Settings(data_dir=str(tmp_path), cpus=2, memory_mb=1024, theme_color="#0f766e").save(config)
        assert client.get("/api/v1/health").json()["theme_color"] == "#0f766e"
        Settings(data_dir=str(tmp_path), cpus=2, memory_mb=1024, theme_color="").save(config)
        assert client.get("/api/v1/health").json()["theme_color"] == ""


def test_init_cli_accepts_theme_color(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "moleditpy-job-server",
            "init",
            "--config",
            str(config),
            "--data-dir",
            str(tmp_path / "data"),
            "--theme-color",
            "#2563EB",
        ],
    )
    assert main() == 0
    assert Settings.load(config).theme_color == "#2563eb"
