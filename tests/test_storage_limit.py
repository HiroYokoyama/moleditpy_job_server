"""A job stopped for its size says so, and the limit is shown before it is reached."""

import json
from types import SimpleNamespace

import pytest

from job_server import worker
from job_server.settings import Settings


def run_supervisor(tmp_path, monkeypatch, used_bytes):
    """A supervisor whose payload runs until it is stopped, or ends at its first wait."""
    settings = Settings(
        data_dir=str(tmp_path / "data"),
        executor="wsl",
        wsl_root="/home/synthetic",
        storage_quota_mb=2048,
    )
    job_id = "synthetic-job"
    control = settings.root / "control" / job_id
    control.mkdir(parents=True)
    work = tmp_path / "linux" / "jobs" / job_id / "work"
    work.mkdir(parents=True)
    spec = {
        "name": "synthetic",
        "command": "echo synthetic",
        "files": [],
        "resources": {"cpus_per_task": 1, "memory_mb": 512, "walltime_seconds": 0},
    }
    (control / "request.json").write_text(json.dumps({"spec": spec}), encoding="utf-8")
    monkeypatch.setattr(worker.Settings, "load", lambda _: settings)
    monkeypatch.setattr(worker.wsl, "native_root", lambda _: tmp_path / "linux")
    payload = SimpleNamespace(returncode=None)
    payload.poll = lambda: payload.returncode

    def wait(timeout=None):
        (work / ".moleditpy_rc").write_text("0\n", encoding="ascii")
        payload.returncode = 0

    payload.wait = wait

    def start(settings, identifier, wrapper, log):
        log.write(b"program output\n")
        log.flush()
        return payload, work / ".server_process"

    def terminate(settings, process, containment, grace=1):
        if payload.returncode is None:
            payload.returncode = -9

    monkeypatch.setattr(worker.wsl, "start", start)
    monkeypatch.setattr(worker.wsl, "terminate", terminate)
    monkeypatch.setattr(worker.native, "directory_size", lambda root: used_bytes)
    worker.main("unused-synthetic-config", job_id)
    result = json.loads((control / "done.json").read_text("utf-8"))
    return result, (work / "job.log").read_text("utf-8")


def test_a_job_over_the_limit_names_the_size_the_limit_and_the_setting(tmp_path, monkeypatch):
    result, log = run_supervisor(tmp_path, monkeypatch, used_bytes=5 * 1024**3 // 2)
    assert result["state"] == "FAILED" and result["exit_code"] == -9
    # The code comes first, as with NEEDS_RECHECK, for anything that looks for it.
    assert result["reason"].startswith("storage_quota: ")
    for part in ("2.50 GiB", "2.00 GiB", "Storage per user/job", "storage_quota_mb"):
        assert part in result["reason"]
    # job.log is what every client shows, an older Job Manager included.
    assert log.startswith("program output\n")
    assert log.splitlines()[-1] == "[Job Server] Job stopped. " + result["reason"]


def test_a_job_at_the_limit_is_left_alone(tmp_path, monkeypatch):
    result, log = run_supervisor(tmp_path, monkeypatch, used_bytes=2 * 1024**3)
    assert result["state"] == "DONE" and result["reason"] == ""
    assert log == "program output\n"


def test_a_log_that_cannot_be_written_does_not_undo_the_stop(tmp_path, monkeypatch):
    def disk_full(descriptor, data):
        raise OSError("disk full")

    monkeypatch.setattr(worker.os, "write", disk_full)
    result, _ = run_supervisor(tmp_path, monkeypatch, used_bytes=3 * 1024**3)
    assert result["state"] == "FAILED"
    assert result["reason"].startswith("storage_quota: ")


def test_the_capabilities_tell_clients_the_limit(client, alice):
    client.app.state.settings.storage_quota_mb = 3072
    body = client.get("/api/v1/capabilities", headers=alice["headers"]).json()
    assert body["storage_quota_mb"] == 3072


# Dashboard ---------------------------------------------------------------


@pytest.fixture
def dashboard(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from job_server.ui.dashboard import Dashboard

    app = QApplication.instance() or QApplication([])
    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path), storage_quota_mb=1000).save(config)
    dialog = Dashboard(config=config)
    dialog.timer.stop()
    yield dialog
    dialog.close()
    app.processEvents()


def label_texts(widget):
    from PySide6.QtWidgets import QLabel

    return [label.text() for label in widget.findChildren(QLabel)]


def test_the_setup_guide_asks_for_the_limit_and_saves_it(dashboard):
    from job_server.ui.units import STORAGE_HELP

    assert STORAGE_HELP in label_texts(dashboard)
    dashboard.create_administrator(("fixture-admin", "synthetic-password"))
    dashboard.open_setup()
    guide = dashboard.setup_dialog
    assert STORAGE_HELP in label_texts(guide)
    # An untouched field keeps the exact megabytes, though it shows 1.0 GiB.
    assert guide.storage.mb() == 1000
    guide.storage.setValue(50)
    guide.apply()
    assert Settings.load(dashboard.config).storage_quota_mb == 50 * 1024
