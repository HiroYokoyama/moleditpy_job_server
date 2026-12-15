"""The server's record of each job, kept in the job's own folder.

The server database is the only place that knows who submitted a job, under
which account and on which machine it ran, what its note said and who changed
it. A folder of results moved off the server, or a database lost with the PC,
leaves nothing but files. So the same facts are written into the job folder,
beside the job's output, as ``.moleditpy_server_job.json``, and Job Manager
reads them back when a job list is rebuilt from a folder.

Job Manager writes its own record (``.moleditpy_job.json``) with what only the
submitting side knows, uploaded with the inputs; this file is the server's.

Written by the maintenance thread whenever a job has new activity -- created,
started, finished, note changed, moved to the finished-jobs folder -- and on
request for every job at once. Each write reads the previous file first and
keeps its history, because old activity rows are archived out of the database
after a few months.
"""

import getpass
import json
import logging
import platform
import socket
import time

from . import PLUGIN_VERSION
from .files import atomic_write, is_link
from .jobs import work_directory

RECORD_NAME = ".moleditpy_server_job.json"
FORMAT = "moleditpy-server-job"
FORMAT_VERSION = 1
#: Largest previous record read back; anything beyond is not one.
MAX_RECORD_BYTES = 4 * 1024 * 1024
#: History entries kept, oldest dropped first.
MAX_HISTORY = 1000
#: Jobs written in one maintenance pass, so the pass stays short.
BATCH = 100
#: Seconds before a record that could not be written is tried again.
RETRY_SECONDS = 60
#: Failed writes after which a job waits for its next activity to be tried again.
MAX_ATTEMPTS = 10
#: States with no job folder of their own yet.
_NO_FOLDER = frozenset({"UPLOADING"})

#: Event names for a job's own activity, as the server records them.
_NOTE_EVENT = "job_note_changed"

#: Jobs whose record is older than their newest activity row.
_STALE = (
    "SELECT j.* FROM jobs j WHERE j.state NOT IN ('UPLOADING') AND j.record_seq < "
    "COALESCE((SELECT MAX(e.seq) FROM events e WHERE e.job_id=j.id), 1) "
    "AND j.id NOT IN (SELECT value FROM json_each(?)) "
    "ORDER BY j.created_at,j.id LIMIT ?"
)


def _stamp(value):
    if not value:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(float(value)))


def _this_machine():
    def safe(call):
        try:
            return str(call() or "")
        except Exception:  # noqa: BLE001 - only a label
            return ""

    return {
        "machine": safe(socket.gethostname),
        "run_as": safe(getpass.getuser),
        "os": safe(platform.platform),
    }


def _usernames(db):
    return {row["id"]: row["username"] for row in db.rows("SELECT id,username FROM users")}


def _events(db, job_id, names):
    entries = []
    for row in db.rows(
        "SELECT seq,actor,timestamp,event,details FROM events WHERE job_id=? ORDER BY seq",
        (job_id,),
    ):
        try:
            details = json.loads(row["details"] or "{}")
        except ValueError:
            details = {}
        entries.append(
            {
                "seq": row["seq"],
                "event": row["event"],
                "at": row["timestamp"],
                "at_text": _stamp(row["timestamp"]),
                "by": names.get(row["actor"], row["actor"] or ""),
                **({"details": details} if details else {}),
            }
        )
    return entries


def read_previous(path):
    try:
        if path.stat().st_size > MAX_RECORD_BYTES:
            return None
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("format") == FORMAT else None


def _merge(older, newer):
    seen, merged = set(), []
    for entry in [*(older or []), *newer]:
        if not isinstance(entry, dict):
            continue
        # The activity row number when there is one: the same row written
        # again must not count twice because, say, its user has since been
        # deleted and it now names an id instead.
        key = (
            entry["seq"]
            if isinstance(entry.get("seq"), int)
            else json.dumps(entry, sort_keys=True, default=str)
        )
        if key not in seen:
            seen.add(key)
            merged.append(entry)
    merged.sort(key=lambda entry: float(entry.get("at") or 0))
    return merged[-MAX_HISTORY:]


def build(db, settings, job, folder, previous=None):
    """The record for one ``jobs`` row whose folder is ``folder``."""
    names = _usernames(db)
    spec = json.loads(job["spec"] or "{}")
    previous = previous or {}
    history = _merge(previous.get("history"), _events(db, job["id"], names))
    notes = [
        {
            "at": entry["at"],
            "at_text": entry.get("at_text"),
            "by": entry.get("by", ""),
            "note": (entry.get("details") or {}).get("note", ""),
            "previous": (entry.get("details") or {}).get("previous", ""),
        }
        for entry in history
        if entry.get("event") == _NOTE_EVENT
    ]
    first_note = spec.get("note", "") if not notes else notes[0]["previous"]
    if first_note:
        # The note it was submitted with, before any change was recorded.
        notes.insert(
            0, {"at": job["created_at"], "by": names.get(job["owner_id"], ""), "note": first_note}
        )
    machine = _this_machine()
    return {
        "format": FORMAT,
        "version": FORMAT_VERSION,
        "writer": {"program": "MoleditPy Job Server", "version": PLUGIN_VERSION},
        "written_at": time.time(),
        "written_at_text": _stamp(time.time()),
        "server_id": db.metadata("server_id"),
        "server_name": machine["machine"],
        "job": {
            "id": job["id"],
            "name": spec.get("name", ""),
            "note": spec.get("note", ""),
            "state": job["state"],
            "exit_code": job["exit_code"],
            "reason": job["reason"],
            "owner_id": job["owner_id"],
            "owner": names.get(job["owner_id"], ""),
            "submitted_at": job["created_at"],
            "submitted_at_text": _stamp(job["created_at"]),
            "started_at": job["started_at"],
            "started_at_text": _stamp(job["started_at"]),
            "ended_at": job["ended_at"],
            "ended_at_text": _stamp(job["ended_at"]),
            "priority": job["priority"],
            "held": bool(job["held"]),
            "force_run": bool(job["force_run"]),
            "execution_os": settings.execution_os,
            "command": spec.get("command", ""),
            "resources": spec.get("resources", {}),
            "fetch_globs": spec.get("fetch_globs", []),
            "auto_download": spec.get("auto_download", True),
            "chain_any": spec.get("chain_any", False),
            "after_job": spec.get("after_job"),
            "files": [
                entry.get("path") for entry in spec.get("files", []) if isinstance(entry, dict)
            ],
        },
        "execution": {
            "work_dir": str(folder),
            "moved_to_finished_folder": bool(job["archive_path"]),
            "execution_os": settings.execution_os,
            # The account and machine the server, and so the job, ran under.
            "run_as": previous.get("execution", {}).get("run_as") or machine["run_as"],
            "run_on": previous.get("execution", {}).get("run_on") or machine["machine"],
            "os": machine["os"],
        },
        "note_history": notes,
        "history": history,
    }


def write(db, settings, job):
    """Write one job's record; the path written, or None when it has no folder."""
    if job["state"] in _NO_FOLDER:
        return None
    folder = work_directory(settings, job["work_root"], job["id"], archive_path=job["archive_path"])
    if not folder.is_dir() or is_link(folder):
        return None
    path = folder / RECORD_NAME
    if is_link(path):
        return None
    record = build(db, settings, job, folder, read_previous(path))
    atomic_write(
        path, (json.dumps(record, indent=1, sort_keys=True, default=str) + "\n").encode("utf-8")
    )
    return path


def _newest_seq(db, job_id):
    row = db.one("SELECT MAX(seq) AS seq FROM events WHERE job_id=?", (job_id,))
    return int(row["seq"] or 1) if row else 1


def _written(db, job_id, seq):
    with db.transaction() as c:
        c.execute("UPDATE jobs SET record_seq=? WHERE id=? AND record_seq<?", (seq, job_id, seq))


def write_stale(db, settings, limit=BATCH, failures=None):
    """Records for jobs with activity since their last record; how many written.

    ``failures`` maps a job ID to (failed writes, monotonic time of the next
    try) and is kept by the caller between passes, so a folder that cannot be
    written waits instead of taking a place in every batch ahead of newer jobs.
    """
    failures = {} if failures is None else failures
    now = time.monotonic()
    waiting = [job_id for job_id, (_, due) in failures.items() if due > now]
    written = 0
    for job in db.rows(_STALE, (json.dumps(waiting), limit)):
        seq = _newest_seq(db, job["id"])
        try:
            path = write(db, settings, job)
        except OSError:
            attempts = failures.get(job["id"], (0, 0))[0] + 1
            logging.warning(
                "Could not write the job record for %s (attempt %d)",
                job["id"],
                attempts,
                exc_info=True,
            )
            if attempts < MAX_ATTEMPTS:
                failures[job["id"]] = (attempts, now + RETRY_SECONDS)
                continue
            path = None
        failures.pop(job["id"], None)
        # A job with no folder, or whose record keeps failing, is marked too,
        # or it is retried every pass; its next activity makes it stale again.
        _written(db, job["id"], seq)
        written += bool(path)
    return written


def write_all(db, settings, stop=None):
    """Every job's record, now: for jobs from before records existed, or folders
    whose record was deleted. Counts of ``written``, ``missing`` (no folder)
    and ``failed``."""
    counts = {"written": 0, "missing": 0, "failed": 0}
    for job in db.rows("SELECT * FROM jobs ORDER BY created_at,id"):
        if stop is not None and stop():
            break
        seq = _newest_seq(db, job["id"])
        try:
            path = write(db, settings, job)
        except OSError:
            logging.warning("Could not write the job record for %s", job["id"], exc_info=True)
            counts["failed"] += 1
            continue
        if path is None:
            counts["missing"] += 1
        else:
            counts["written"] += 1
            _written(db, job["id"], seq)
    return counts
