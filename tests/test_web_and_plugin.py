from job_server import initialize


def test_missing_libraries_show_dialog_and_allow_retry(monkeypatch):
    import sys
    import types
    import pytest

    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QMessageBox
    import importlib.util

    messages, windows, actions = [], [], []
    missing = {"cryptography", "uvicorn"}
    original = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: None if name in missing else original(name)
    )
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args))
    monkeypatch.setattr("job_server.plugin.server_outdated", lambda _config: {})

    class Context:
        def add_menu_action(self, path, callback, **kwargs):
            actions.append(callback)

        def get_window(self, name):
            return None

        def get_main_window(self):
            return None

        def register_window(self, name, window):
            windows.append(window)

    initialize(Context())
    assert not messages  # Plugin loading stays lazy.
    assert len(actions) == 1
    for _ in range(3):
        actions[0]()
    assert len(messages) == 3
    assert all("cryptography" in message[2] and "uvicorn" in message[2] for message in messages)
    assert "pip install" in messages[0][2]
    assert not windows

    class FakeDashboard:
        def __init__(self, parent):
            pass

        def show(self):
            pass

    module = types.ModuleType("job_server.ui.dashboard")
    module.Dashboard = FakeDashboard
    monkeypatch.setitem(sys.modules, "job_server.ui.dashboard", module)
    missing.clear()
    actions[0]()
    assert len(windows) == 1

    def broken_import(parent):
        raise ModuleNotFoundError("Missing transitive library", name="cffi")

    module.Dashboard = broken_import
    actions[0]()
    assert "cffi" in messages[-1][2]
    assert len(windows) == 1


def test_web_assets_and_security_headers(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Submit a job" in response.text
    assert '<body class="signed-out">' in response.text
    assert '<script src="/assets/app.js" defer>' in response.text
    assert 'type="module"' not in response.text
    assert '<section id="login" class="panel">' in response.text
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert client.get("/assets/app.js").status_code == 200
    assert client.get("/assets/app.css").status_code == 200
    assert (
        client.get("/api/v1/health", headers={"Origin": "http://127.0.0.1:8766"}).status_code == 200
    )
    assert (
        client.get("/api/v1/health", headers={"Origin": "https://evil.example"}).status_code == 403
    )


def test_tailnet_origin_is_permitted_only_after_explicit_configuration(client):
    origin = "https://compute.example.ts.net"
    assert client.get("/assets/app.js", headers={"Origin": origin}).status_code == 403
    client.app.state.settings.public_url = origin
    assert client.get("/assets/app.js", headers={"Origin": origin}).status_code == 200
    assert client.get("/api/v1/health", headers={"Origin": origin}).status_code == 200
    assert (
        client.get("/api/v1/health", headers={"Origin": "https://other.example.ts.net"}).status_code
        == 403
    )


def test_multiple_origins_are_exact_and_do_not_bypass_authentication(client):
    settings = client.app.state.settings
    settings.public_urls = ["https://compute.example.ts.net", "http://192.168.1.2:8080"]
    settings.allow_lan_http = True
    settings.validate()
    for origin in settings.public_urls:
        assert client.get("/api/v1/health", headers={"Origin": origin}).status_code == 200
        assert client.get("/api/v1/jobs", headers={"Origin": origin}).status_code == 401
    for origin in [
        "http://192.168.1.2:8081",
        "http://192.168.1.2:8080.evil.org",
        "https://compute.example.ts.net.evil.org",
    ]:
        assert client.get("/api/v1/health", headers={"Origin": origin}).status_code == 403


def test_plugin_registration_is_lazy_and_uses_supported_context():
    class Context:
        def __init__(self):
            self.actions = []

        def add_menu_action(self, path, callback, **kwargs):
            assert kwargs["icon"].endswith("icon.png")
            self.actions.append((path, callback))

    context = Context()
    initialize(context)
    # Users & Devices and Settings are dashboard tabs, not separate menu entries.
    assert [path for path, _ in context.actions] == ["Extensions/Job Server..."]


def test_gui_construction_has_no_listener(tmp_path):
    import pytest

    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    app = QApplication.instance() or QApplication([])
    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(config)
    dialog = Dashboard(config=config)
    assert dialog.tabs.count() == 4
    # The banner reports the server state; the message line waits for an action.
    assert dialog.message.text() == ""
    dialog.close()
    app.processEvents()
    assert not dialog.timer.isActive()
    dialog.show()
    assert dialog.timer.isActive()
    dialog.close()


def test_gui_start_adopts_saved_port(tmp_path, monkeypatch):
    import pytest

    pytest.importorskip("PySide6")
    import time
    from PySide6.QtWidgets import QApplication, QMessageBox
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(config)
    dialog = Dashboard(config=config)
    dialog.timer.stop()
    dialog.settings.port = 8879

    def offline(*args, **kwargs):
        raise OSError("test daemon is offline")

    # On the class: starting on a new port replaces dialog.client, and a real
    # refused connect to 127.0.0.1 takes seconds on Windows.
    monkeypatch.setattr("job_server.client.JobServerClient.request", offline)
    commands = []
    monkeypatch.setattr("job_server.lifecycle.wait_until_ready", lambda *args: None)
    monkeypatch.setattr(
        "job_server.lifecycle.subprocess.Popen", lambda args, **kwargs: commands.append(args)
    )
    dialog.start_daemon()
    deadline = time.monotonic() + 30
    while dialog.busy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert not dialog.busy
    assert commands
    assert dialog.client.url == "http://127.0.0.1:8879"
    assert Settings.load(config).port == 8879
    dialog.close()


def test_gui_refuses_listener_that_does_not_hold_daemon_lock(tmp_path, monkeypatch):
    import pytest

    pytest.importorskip("PySide6")
    import time
    from PySide6.QtWidgets import QApplication, QMessageBox
    from job_server.instance import InstanceLock
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(config)
    dialog = Dashboard(config=config)
    dialog.timer.stop()
    sent = []

    def answering(method, path, body=None, **kwargs):
        sent.append((method, path, body))
        return {"status": "ok", "server_version": "impostor"}

    monkeypatch.setattr(dialog.client, "request", answering)
    monkeypatch.setattr("job_server.lifecycle.subprocess.Popen", lambda *args, **kwargs: None)

    def run(call):
        call()
        deadline = time.monotonic() + 5
        while dialog.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert not dialog.busy

    # Something answers /health, but no daemon holds this data directory's lock.
    run(dialog.start_daemon)
    assert "not this Job Server" in dialog.message.text()
    monkeypatch.setattr(dialog, "credentials", lambda title: ("admin", "example-password-123"))
    run(dialog.sign_in)
    assert "not this Job Server" in dialog.message.text()
    assert not any(path == "/auth/login" for _, path, _ in sent)

    # A held lock alone is not proof that this HTTP port belongs to the daemon.
    lock = InstanceLock(tmp_path).acquire()
    try:
        run(dialog.start_daemon)
        assert "not this Job Server" in dialog.message.text()
        assert not any(path == "/auth/login" for _, path, _ in sent)
    finally:
        lock.release()
    dialog.close()
