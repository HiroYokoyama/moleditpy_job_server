"""Detached supervisor. It owns the payload and outlives daemon/GUI restarts."""

import json
from pathlib import Path
import os
import subprocess
import sys
import time

import psutil

from .core import build_wrapper
from .executor import native, wsl
from .settings import Settings
from .files import atomic_write

#: Seconds between checks for cancellation, the walltime and the job's exit.
POLL_SECONDS = 0.5
#: Shortest gap between storage quota checks. Walking a large scratch folder is
#: costly, so the gap also grows to SIZE_CHECK_FACTOR times the last walk's time,
#: keeping the walk under about 2% of one core.
SIZE_CHECK_SECONDS = 10
SIZE_CHECK_FACTOR = 50


def atomic_json(path, value):
    atomic_write(path, json.dumps(value).encode("utf-8"))


def storage_quota_reason(used_bytes, quota_mb):
    """Why a job was stopped for its size, and what an administrator can change.

    ASCII only: the text also goes to job.log, whose encoding is the program's.
    """
    return (
        f"storage_quota: the work folder, scratch files included, held {used_bytes / 1024**3:.2f} "
        f"GiB, over this server's limit of {quota_mb / 1024:.2f} GiB per job. An administrator can "
        'raise it with "Storage per user/job" in the Job Server settings (storage_quota_mb).'
    )


def note_in_log(log, text):
    """Add a line to job.log, which every client can show, once the payload is gone."""
    try:
        # Not through the buffer: the stop itself must stand even when the disk is full.
        log.seek(0, os.SEEK_END)
        os.write(log.fileno(), f"\n[Job Server] Job stopped. {text}\n".encode("ascii"))
    except OSError:
        pass


def main(config, job_id):
    settings = Settings.load(config)
    control = settings.root / "control" / job_id
    request = json.loads((control / "request.json").read_text("utf-8"))
    spec = request["spec"]
    work_root = request.get("work_root") or settings.root
    work = (
        (wsl.native_root(settings) if settings.execution_os == "wsl" else Path(work_root))
        / "jobs"
        / job_id
        / "work"
    )
    identity = {"pid": os.getpid(), "process_started": psutil.Process().create_time()}
    atomic_json(control / "worker.json", identity)
    process, containment = None, None
    reason = ""
    outcome = {"state": "FAILED", "exit_code": None}
    try:
        if (control / "cancel").exists():
            outcome = {"state": "CANCELLED", "exit_code": None}
            return
        windows = settings.execution_os == "windows"
        execution_dir = (
            settings.wsl_root + "/jobs/" + job_id + "/work"
            if settings.execution_os == "wsl"
            else str(work)
        )
        script, payload = build_wrapper(spec, execution_dir, windows, settings.job_setup_commands)
        wrapper = work / ("moleditpy_run.ps1" if windows else "moleditpy_run.sh")
        wrapper.write_text(script, encoding="utf-8-sig" if windows else "utf-8", newline="\n")
        if payload:
            (work / "payload.ps1").write_text(payload, encoding="utf-8-sig", newline="\n")
        with (work / "job.log").open("wb") as log:
            process, containment = (
                wsl.start(settings, job_id, wrapper, log)
                if settings.execution_os == "wsl"
                else native.start(wrapper, log, windows)
            )
            if settings.execution_os == "linux":
                # The payload leads its own process group. The daemon checks the group
                # if this supervisor disappears, to tell whether the job still runs.
                atomic_json(control / "payload.json", {"pgid": process.pid})
            walltime = spec["resources"]["walltime_seconds"]
            deadline = time.monotonic() + walltime if walltime else None
            quota = settings.storage_quota_mb * 1024 * 1024
            next_size_check = time.monotonic()
            while process.poll() is None:
                cancel = (control / "cancel").exists()
                timed_out = deadline is not None and time.monotonic() > deadline
                too_large = False
                if not (cancel or timed_out) and time.monotonic() >= next_size_check:
                    started = time.monotonic()
                    used = native.directory_size(work)
                    too_large = used > quota
                    spent = time.monotonic() - started
                    next_size_check = time.monotonic() + max(
                        SIZE_CHECK_SECONDS, spent * SIZE_CHECK_FACTOR
                    )
                if cancel or too_large or timed_out:
                    reason = (
                        "cancelled"
                        if cancel
                        else storage_quota_reason(used, settings.storage_quota_mb)
                        if too_large
                        else "walltime_exceeded"
                    )
                    if settings.execution_os == "wsl":
                        wsl.terminate(settings, process, containment)
                        containment = None
                    else:
                        native.terminate(process, containment)
                    outcome = {
                        "state": "CANCELLED" if cancel else "FAILED",
                        "exit_code": process.returncode,
                    }
                    if too_large:
                        note_in_log(log, reason)
                    break
                try:
                    # Returns at once when the job exits, instead of sleeping blind.
                    process.wait(timeout=POLL_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            else:
                return_code = process.returncode
                sentinel = work / ".moleditpy_rc"
                try:
                    rc = int(sentinel.read_text("ascii").strip())
                    # The separately launched payload is authoritative for native exit.
                    if return_code and rc == 0:
                        rc = return_code
                    outcome = {"state": "DONE" if rc == 0 else "FAILED", "exit_code": rc}
                except (OSError, ValueError):
                    outcome = {"state": "LOST", "exit_code": return_code}
                    reason = "missing_or_invalid_sentinel"
            if containment and settings.execution_os == "wsl":
                # A successful shell may leave background descendants in its
                # Linux process group after wsl.exe itself has returned.
                wsl.terminate(settings, process, containment, grace=0.1)
                containment = None
            elif containment:
                containment.terminate()
                containment.close()
                containment = None
            elif settings.execution_os == "linux":
                # Clean up descendants that backgrounded themselves after the shell exited.
                native.terminate(process, None, grace=0.1)
    except Exception as exc:
        reason = f"worker_error:{type(exc).__name__}"
        outcome = {"state": "FAILED", "exit_code": None}
        if process is not None:
            # Stop whatever is left, even when the leader has already exited, as
            # cancelling does. Only a stop that could not be completed leaves the
            # job for an administrator to recheck.
            try:
                if settings.execution_os == "wsl":
                    wsl.terminate(settings, process, containment)
                    containment = None
                else:
                    native.terminate(process, containment)
                outcome["exit_code"] = process.returncode
            except Exception:
                outcome = {"state": "LOST", "exit_code": None}
                reason = "termination_needs_recheck"
        with (control / "error.log").open("a", encoding="utf-8") as stream:
            stream.write(f"{type(exc).__name__}: {exc}\n")
    finally:
        if containment and settings.execution_os != "wsl":
            containment.close()
        atomic_json(
            control / "done.json",
            {**outcome, "reason": reason, "ended_at": time.time(), **identity},
        )


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
