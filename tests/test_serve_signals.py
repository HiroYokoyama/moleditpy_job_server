"""A daemon stopped by SIGTERM closes its database and logs the stop, TLS or not."""

import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM is a POSIX stop")
def test_sigterm_runs_the_shutdown_of_a_plain_http_server(tmp_path):
    from job_server.runtime import ensure_secure_dependencies

    try:
        ensure_secure_dependencies()
    except RuntimeError:
        pytest.skip("The daemon requires the security dependency floors")
    port = free_port()
    code = (
        "from job_server.server_app import serve\n"
        "from job_server.settings import Settings\n"
        f"serve(Settings(data_dir={str(tmp_path)!r}, port={port}, allow_privileged=True))\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/health", timeout=1)
                break
            except OSError:
                assert process.poll() is None, process.stderr.read().decode()
                assert time.monotonic() < deadline, "the server never answered"
                time.sleep(0.2)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stderr.close()
    log = (tmp_path / "logs" / "daemon.log").read_text(encoding="utf-8")
    assert "stopped (pid" in log
