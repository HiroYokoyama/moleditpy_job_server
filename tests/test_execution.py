import json
import os
import subprocess
import sys
import time

import psutil
import pytest

from job_server.core import build_wrapper
from job_server.db import Database
from job_server.instance import InstanceLock
from job_server.jobs import Jobs
from job_server.scheduler import Scheduler
from .conftest import enroll, reserve


#: Windows CI starts a detached Python worker and a cold PowerShell under
#: xdist and coverage, which now and then takes longer than 20 seconds. These
#: tests check execution, not latency; a wait still returns as soon as it can.
NATIVE_WAIT = 60 if os.name == "nt" else 20


def wait_job(client, job_id, state, timeout=NATIVE_WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        client.app.state.scheduler.tick()
        job = client.app.state.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if job["state"] in state:
            return job
        time.sleep(0.1)
    control = client.app.state.settings.root / "control" / job_id
    details = [p.read_text(errors="replace") for p in control.glob("*.log")]
    pytest.fail(f"Job did not reach {state}: {job}; {details}")


@pytest.mark.parametrize("rc", [0, 7])
def test_native_execution_preserves_explicit_exit(client, alice, rc):
    response = reserve(client, alice, command=f"echo example; exit {rc}")
    job_id = response.json()["id"]
    client.post(f"/api/v1/jobs/{job_id}/commit", headers=alice["headers"])
    job = wait_job(client, job_id, {"DONE", "FAILED", "LOST"})
    assert job["state"] == ("DONE" if rc == 0 else "FAILED")
    assert job["exit_code"] == rc
    assert (
        "example"
        in client.get(f"/api/v1/jobs/{job_id}/log", headers=alice["headers"]).json()["text"]
    )


def test_bash_wrapper_real_command(tmp_path):
    if os.name == "nt":
        shell = r"C:\Program Files\Git\bin\bash.exe"
        if not os.path.exists(shell):
            pytest.skip("Git Bash unavailable")
    else:
        shell = "/bin/bash"
    input_name = "input ' with {stem}.inp"
    (tmp_path / input_name).write_text("input text")
    spec = {
        "name": "example",
        "command": "cat {input} > result.out; exit 7",
        "files": [{"path": input_name}],
        "resources": {"cpus_per_task": 1, "memory_mb": 512, "walltime_seconds": 30},
    }
    script, _ = build_wrapper(spec, tmp_path.as_posix())
    path = tmp_path / "run.sh"
    # LF on Windows too: Git Bash reads "cd <dir>\r" as a folder that does not exist.
    path.write_text(script, encoding="utf-8", newline="\n")
    result = subprocess.run([shell, path.as_posix()], capture_output=True, timeout=10)
    assert result.returncode == 7, result.stderr
    assert (tmp_path / "result.out").read_text() == "input text"
    assert (tmp_path / ".moleditpy_rc").read_text().strip() == "7"


def test_wsl_worker_writes_posix_text_and_cleans_background_group(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from job_server import worker
    from job_server.settings import Settings

    settings = Settings(data_dir=str(tmp_path / "data"), executor="wsl", wsl_root="/home/synthetic")
    job_id = "synthetic-job"
    control = settings.root / "control" / job_id
    control.mkdir(parents=True)
    work = tmp_path / "linux" / "jobs" / job_id / "work"
    work.mkdir(parents=True)
    spec = {
        "name": "synthetic",
        "command": "echo synthetic",
        "files": [],
        "resources": {"cpus_per_task": 1, "memory_mb": 512, "walltime_seconds": 30},
    }
    (control / "request.json").write_text(json.dumps({"spec": spec}), encoding="utf-8")
    monkeypatch.setattr(worker.Settings, "load", lambda _: settings)
    monkeypatch.setattr(worker.wsl, "native_root", lambda _: tmp_path / "linux")
    group = SimpleNamespace(alive=False)

    def start(settings, identifier, wrapper, log):
        group.alive = True
        # A CRLF script cannot install the Bash EXIT trap on WSL.
        if b"\r\n" not in wrapper.read_bytes():
            (work / ".moleditpy_rc").write_text("0\n", encoding="ascii")
        return SimpleNamespace(poll=lambda: 0, returncode=0), work / ".server_process"

    def terminate(*args, **kwargs):
        group.alive = False

    monkeypatch.setattr(worker.wsl, "start", start)
    monkeypatch.setattr(worker.wsl, "terminate", terminate)
    worker.main("unused-synthetic-config", job_id)
    result = json.loads((control / "done.json").read_text())
    assert result["state"] == "DONE"
    assert not group.alive


def test_cpu_memory_queue_and_restart_reconciliation(client, alice):
    command = "Start-Sleep -Seconds 3" if os.name == "nt" else "sleep 3"
    request = {"cpus_per_task": 2, "memory_mb": 1024, "walltime_seconds": 15}
    first = reserve(client, alice, command=command, resources=request).json()["id"]
    second = reserve(client, alice, command="echo second", resources=request).json()["id"]
    for identifier in (first, second):
        client.post(f"/api/v1/jobs/{identifier}/commit", headers=alice["headers"])
    scheduler = client.app.state.scheduler
    scheduler.tick()
    scheduler.tick()
    assert scheduler.resources()["running"] == 1
    assert scheduler.resources()["reserved_cpus"] == 2
    # Reopen a second store/scheduler after releasing the old dispatcher; active
    # supervisors are identified by pid + creation time and are never relaunched.
    settings = client.app.state.settings
    db = Database(settings.root)
    recovered = Scheduler(db, Jobs(db, settings), settings)
    recovered.reconcile()
    assert db.one("SELECT state FROM jobs WHERE id=?", (first,))["state"] == "RUNNING"
    client.app.state.scheduler = recovered
    try:
        wait_job(client, first, {"DONE"})
        wait_job(client, second, {"DONE"})
        assert (
            len(
                db.rows(
                    "SELECT * FROM events WHERE event='dispatch_claimed' AND job_id=?", (first,)
                )
            )
            == 1
        )
    finally:
        db.close()
        client.app.state.scheduler = scheduler


def test_running_cancel_waits_for_process_tree_exit(client, alice):
    executable = sys.executable.replace("\\", "/")
    code = "import time; time.sleep(30)"
    command = f"& '{executable}' -c '{code}'" if os.name == "nt" else f"'{executable}' -c '{code}'"
    job_id = reserve(client, alice, command=command).json()["id"]
    client.post(f"/api/v1/jobs/{job_id}/commit", headers=alice["headers"])
    client.app.state.scheduler.tick()
    control = client.app.state.settings.root / "control" / job_id
    deadline = time.monotonic() + NATIVE_WAIT
    while not (control / "worker.json").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    if not (control / "worker.json").exists():
        pytest.fail("The supervisor did not record itself")
    supervisor = psutil.Process(json.loads((control / "worker.json").read_text())["pid"])

    def sleeper_started():
        for child in supervisor.children(recursive=True):
            try:
                if any(code in part for part in child.cmdline()):
                    return True
            except psutil.Error:
                pass
        return False

    # Without the payload's own process in hand, the check below would pass vacuously.
    while not sleeper_started() and time.monotonic() < deadline:
        time.sleep(0.1)
    if not sleeper_started():
        pytest.fail("The payload's process did not start")
    descendants = supervisor.children(recursive=True)
    response = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=alice["headers"])
    assert response.json()["state"] == "RUNNING"
    job = wait_job(client, job_id, {"CANCELLED"})
    assert job["reason"] == "cancelled"
    for child in descendants:
        try:
            assert not child.is_running() or child.status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            pass


def test_walltime_stops_native_payload(client, alice):
    command = "Start-Sleep -Seconds 30" if os.name == "nt" else "sleep 30"
    resources = {"cpus_per_task": 1, "memory_mb": 512, "walltime_seconds": 1}
    job_id = reserve(client, alice, command=command, resources=resources).json()["id"]
    client.post(f"/api/v1/jobs/{job_id}/commit", headers=alice["headers"])
    job = wait_job(client, job_id, {"FAILED"})
    assert job["reason"] == "walltime_exceeded"


def test_single_instance_lock_rejects_double_start(tmp_path):
    first = InstanceLock(tmp_path).acquire()
    try:
        with pytest.raises(RuntimeError):
            InstanceLock(tmp_path).acquire()
    finally:
        first.release()
    second = InstanceLock(tmp_path).acquire()
    second.release()


def test_ambiguous_claim_keeps_allocation_and_never_relaunches(client, alice):
    job_id = reserve(client, alice).json()["id"]
    with client.app.state.db.transaction() as c:
        c.execute(
            "UPDATE jobs SET state='RUNNING',started_at=? WHERE id=?", (time.time() - 20, job_id)
        )
    client.app.state.scheduler.tick()
    job = client.app.state.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert job["state"] == "RUNNING"
    assert "NEEDS_RECHECK" in job["reason"]
    assert client.app.state.scheduler.resources()["reserved_cpus"] == 1


def test_two_users_share_admission_and_user_concurrency_limit(client, alice):
    bob = enroll(client, "bob")
    client.app.state.settings.max_active_per_user = 1
    command = (
        "Start-Sleep -Seconds 1; Write-Output example"
        if os.name == "nt"
        else "sleep 1; echo example"
    )
    first = reserve(client, alice, command=command).json()["id"]
    pending = reserve(client, alice, command=command).json()["id"]
    other = reserve(client, bob, command=command).json()["id"]
    for identifier, identity in ((first, alice), (pending, alice), (other, bob)):
        assert (
            client.post(
                f"/api/v1/jobs/{identifier}/commit", headers=identity["headers"]
            ).status_code
            == 200
        )
    scheduler = client.app.state.scheduler
    scheduler.tick()
    scheduler.tick()
    assert scheduler.resources()["running"] == 2
    assert scheduler.resources()["reserved_cpus"] == 2
    assert scheduler.resources()["reserved_memory_mb"] == 1024
    assert (
        client.app.state.db.one("SELECT state FROM jobs WHERE id=?", (pending,))["state"]
        == "PENDING"
    )
    for identifier in (first, pending, other):
        assert wait_job(client, identifier, {"DONE"})["exit_code"] == 0


def test_a_job_gets_the_import_path_the_server_was_started_with(monkeypatch):
    from job_server.runtime import module_environment, payload_environment

    for original in (None, "/opt/own"):
        monkeypatch.delenv("PYTHONPATH", raising=False)
        if original:
            monkeypatch.setenv("PYTHONPATH", original)
        # The dashboard starts the daemon, and the daemon starts the supervisor.
        with monkeypatch.context() as nested:
            for _ in range(2):
                for name, value in module_environment().items():
                    nested.setenv(name, value)
            assert os.environ["PYTHONPATH"].split(os.pathsep)[0]
            assert "" not in os.environ["PYTHONPATH"].split(os.pathsep)
            environment = payload_environment()
        assert environment.get("PYTHONPATH") == original
        assert not any("ORIGINAL_PYTHONPATH" in name for name in environment)


def test_the_servers_import_path_does_not_reach_a_real_job(client, alice, monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    command = 'echo "path=[$env:PYTHONPATH]"' if os.name == "nt" else 'echo "path=[$PYTHONPATH]"'
    job_id = reserve(client, alice, command=command).json()["id"]
    client.post(f"/api/v1/jobs/{job_id}/commit", headers=alice["headers"])
    assert wait_job(client, job_id, {"DONE", "FAILED", "LOST"})["state"] == "DONE"
    text = client.get(f"/api/v1/jobs/{job_id}/log", headers=alice["headers"]).json()["text"]
    assert "path=[]" in text


STDERR_THEN_MORE = "cmd /c 'echo warning 1>&2 & echo energy'"


@pytest.mark.skipif(os.name != "nt", reason="Native PowerShell payload")
@pytest.mark.parametrize(
    "command, code, text",
    [
        (f"{STDERR_THEN_MORE} 2>&1", 0, "energy"),
        (f"{STDERR_THEN_MORE} 2> err.txt", 0, "energy"),
        (f"{STDERR_THEN_MORE} 2>&1 | Tee-Object out.txt", 0, "energy"),
        ("cmd /c 'echo warning 1>&2 & exit 5' 2>&1", 5, "warning"),
        ("Copy-Item missing.txt here.txt; echo after", 1, "missing.txt"),
        ("no-such-program-example input.inp; echo after", 1, "no-such-program-example"),
        ("Remove-Item missing.txt -ErrorAction SilentlyContinue; echo after", 0, "after"),
        ("Remove-Item missing.txt -EA 0; echo after", 0, "after"),
        (
            "$ErrorActionPreference = 'SilentlyContinue'; Remove-Item missing.txt; echo after",
            0,
            "after",
        ),
        ("echo done; exit 7", 7, "done"),
    ],
)
def test_windows_payload_stops_on_errors_but_not_on_program_stderr(tmp_path, command, code, text):
    spec = {
        "name": "example",
        "command": command,
        "files": [],
        "resources": {"cpus_per_task": 1, "memory_mb": 512, "walltime_seconds": 30},
    }
    _, payload = build_wrapper(spec, str(tmp_path), windows=True)
    path = tmp_path / "payload.ps1"
    path.write_text(payload, encoding="utf-8-sig", newline="\n")
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            path,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
    )
    assert result.returncode == code, result.stdout + result.stderr
    assert text in result.stdout + result.stderr
    assert code != 1 or "after" not in result.stdout.splitlines()
