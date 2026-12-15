"""Memory shown in tenths of a GiB must not move a megabyte value nobody edited."""

import pytest


@pytest.fixture
def app():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture
def dashboard_for(app, tmp_path):
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    opened = []

    def make(**values):
        config = tmp_path / "settings.json"
        Settings(data_dir=str(tmp_path), **values).save(config)
        dialog = Dashboard(config=config)
        dialog.timer.stop()
        opened.append(dialog)
        return dialog

    yield make
    for dialog in opened:
        dialog.close()
    app.processEvents()


@pytest.mark.parametrize("mb", [1000, 4000, 15923, 16087])
def test_an_untouched_field_keeps_the_exact_megabytes(app, mb):
    from job_server.ui.units import GBSpinBox

    field = GBSpinBox(1 << 20)
    field.set_mb(mb)
    assert field.mb() == mb
    field.setValue(2.0)
    assert field.mb() == 2048


def test_a_value_clamped_to_the_range_is_not_kept(app):
    from job_server.ui.units import GBSpinBox

    field = GBSpinBox(2048)
    field.set_mb(4000)
    assert field.mb() == 2048


def test_saving_an_untouched_form_changes_nothing(dashboard_for):
    dashboard = dashboard_for(memory_mb=16087, storage_quota_mb=1000)
    assert dashboard.save_settings()
    assert dashboard.settings.memory_mb == 16087
    assert dashboard.settings.storage_quota_mb == 1000
    assert not dashboard._unapplied


def reservation_dialog(dashboard, monkeypatch, resources, edit):
    from PySide6.QtWidgets import QDialog

    dashboard.client.key_path.parent.mkdir(parents=True, exist_ok=True)
    dashboard.client.key_path.write_text("synthetic placeholder")
    dashboard.fill(dashboard.jobs, [("name", "user01", "RUNNING", 0, "job-id")], ["job-id"])
    dashboard.jobs.setCurrentCell(0, 0)
    dashboard.job_records = {"job-id": {"state": "RUNNING", "spec": {"resources": resources}}}
    calls = []
    monkeypatch.setattr(dashboard, "task", lambda call, *args, **kwargs: call())
    monkeypatch.setattr(dashboard.client, "request", lambda *args: calls.append(args))

    def accept(dialog):
        from job_server.ui.units import FocusSpinBox

        edit(dialog.findChild(FocusSpinBox))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", accept)
    dashboard.change_resources()
    return calls[0][2]


def test_changing_only_the_cores_keeps_the_memory(dashboard_for, monkeypatch):
    dashboard = dashboard_for(cpus=8, memory_mb=16384)
    body = reservation_dialog(
        dashboard,
        monkeypatch,
        {"cpus_per_task": 4, "memory_mb": 1000},
        lambda cores: cores.setValue(2),
    )
    assert body == {"cpus_per_task": 2, "memory_mb": 1000}


def test_a_reservation_over_the_budget_is_not_cut_on_ok(dashboard_for, monkeypatch):
    dashboard = dashboard_for(cpus=4, memory_mb=8192)
    body = reservation_dialog(
        dashboard, monkeypatch, {"cpus_per_task": 6, "memory_mb": 12000}, lambda cores: None
    )
    assert body == {"cpus_per_task": 6, "memory_mb": 12000}
