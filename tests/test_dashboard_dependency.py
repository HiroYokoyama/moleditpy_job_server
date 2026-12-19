"""Changing and clearing a waiting job's after_job dependency from the GUI dashboard."""

import pytest


@pytest.fixture
def dashboard(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    app = QApplication.instance() or QApplication([])
    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(config)
    dialog = Dashboard(config=config)
    dialog.timer.stop()
    yield dialog
    dialog.close()
    app.processEvents()


def test_dependency_action_is_in_jobs_context_menu_and_enabled_only_for_pending(dashboard):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTableWidgetItem

    assert dashboard.dependency_action in dashboard._context_actions(dashboard.jobs)

    dashboard.job_records = {
        "job-run": {"id": "job-run", "state": "RUNNING", "display_state": "RUNNING", "spec": {}},
        "job-wait": {"id": "job-wait", "state": "PENDING", "display_state": "BLOCKED", "spec": {}},
    }
    dashboard.jobs.setSortingEnabled(False)
    dashboard.jobs.setRowCount(2)
    for row, jid in enumerate(("job-run", "job-wait")):
        item = QTableWidgetItem(jid)
        item.setData(Qt.ItemDataRole.UserRole, jid)
        dashboard.jobs.setItem(row, 0, item)

    dashboard.jobs.setCurrentCell(0, 0)
    dashboard.jobs.selectRow(0)
    dashboard._update_job_actions()
    assert not dashboard.dependency_action.isEnabled()

    dashboard.jobs.setCurrentCell(1, 0)
    dashboard.jobs.selectRow(1)
    dashboard._update_job_actions()
    assert dashboard.dependency_action.isEnabled()


def test_change_dependency_dialog_posts_selected_predecessor_and_chain_any(dashboard, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QTableWidgetItem

    dashboard.job_records = {
        "job-1": {
            "id": "job-1",
            "number": 1,
            "state": "RUNNING",
            "display_state": "RUNNING",
            "created_at": 10,
            "spec": {"name": "opt"},
        },
        "job-2": {
            "id": "job-2",
            "number": 2,
            "state": "PENDING",
            "display_state": "QUEUED",
            "created_at": 20,
            "spec": {"name": "freq", "after_job": None, "chain_any": False},
        },
    }
    dashboard.jobs.setRowCount(1)
    item = QTableWidgetItem("2")
    item.setData(Qt.ItemDataRole.UserRole, "job-2")
    dashboard.jobs.setItem(0, 0, item)
    dashboard.jobs.selectRow(0)

    monkeypatch.setattr(dashboard, "require_admin_registration", lambda: True)
    sent = []
    monkeypatch.setattr(
        dashboard,
        "task",
        lambda call, on_ok=None, **kwargs: sent.append((call(), kwargs.get("success_message"))),
    )
    monkeypatch.setattr(
        dashboard.client,
        "request",
        lambda method, path, body=None: (method, path, body),
    )

    def fake_exec(dialog):
        combo = dialog.findChild(QComboBox)
        checkbox = dialog.findChild(QCheckBox)
        assert combo is not None and checkbox is not None
        assert not checkbox.isEnabled()
        combo.setCurrentIndex(1)
        assert checkbox.isEnabled()
        checkbox.setChecked(True)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", fake_exec)
    dashboard.change_dependency()

    assert sent == [
        (
            ("POST", "/jobs/job-2/dependency", {"after_job": "job-1", "chain_any": True}),
            "Dependency updated.",
        )
    ]
