"""Logs are written as UTF-8, and printing them never fails on a narrower console."""

import io

import pytest


def test_output_the_console_cannot_encode_is_replaced():
    from job_server.cli import _SafeStream

    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="cp932", newline="\n")
    _SafeStream(console).write("résumé � 😀 計算\n")
    console.flush()
    assert raw.getvalue().decode("cp932") == "r?sum? ? ? 計算\n"


def test_daemon_log_is_utf8(tmp_path, monkeypatch):
    import logging

    from job_server import runtime, server_app
    from job_server.settings import Settings

    configured = {}

    def stop(settings):
        raise RuntimeError("synthetic stop")

    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: configured.update(kwargs))
    monkeypatch.setattr(runtime, "ensure_secure_dependencies", lambda: None)
    monkeypatch.setattr(server_app, "create_app", stop)
    with pytest.raises(RuntimeError, match="synthetic stop"):
        server_app.serve(Settings(data_dir=str(tmp_path), allow_privileged=True))
    assert configured["encoding"] == "utf-8"
    assert configured["filename"] == tmp_path / "logs" / "daemon.log"
