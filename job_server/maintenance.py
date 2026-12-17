"""Background upkeep: move ended jobs out of the working directory, back up the database,
and move activity log rows older than a few months into monthly archive files.

Runs on its own thread next to the dispatcher, so a long copy or backup never
delays starting the next job. Only the process that dispatches runs it.
"""

import calendar
import errno
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path

from .auth import DELETED_ROLE
from .files import DEVICES, HashingStopped, disk_usage, is_link, manifest_record
from .jobs import TERMINAL, work_directory

#: Seconds between maintenance passes.
INTERVAL = 5
#: Seconds between disk measurements of one running job: often enough for
#: the job lists to track a calculation's output growth, rare enough that
#: the stat-only walk is never a load on the PC doing the computing.
MEASURE_INTERVAL = 60
#: Seconds to wait before retrying a move that failed, such as a file held open.
RETRY_SECONDS = 60
#: Failed moves after which a job is left where it is.
MAX_ATTEMPTS = 10
#: Seconds without upload activity after which a job still uploading is cancelled.
UPLOAD_EXPIRY = 24 * 3600
BACKUP_PREFIX = "server-"
BACKUP_SUFFIX = ".db"
EVENT_ARCHIVE_PREFIX = "events-"
#: Most activity log rows moved in one pass, so the database lock is held only briefly.
EVENT_BATCH = 5000
EVENT_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, job_id TEXT, actor TEXT, "
    "timestamp REAL NOT NULL, event TEXT NOT NULL, details TEXT NOT NULL)"
)
#: Submission time at the start of a moved folder's name; sorts by name in time order.
FOLDER_TIME_FORMAT = "%Y%m%d-%H%M"
#: Bytes copied between checks for a stop request when a move crosses volumes.
COPY_CHUNK = 16 * 1024 * 1024
_UNSAFE = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
#: Longest folder name component kept, in characters and in UTF-8 bytes. Filesystems
#: limit a name to 255 bytes, and a moved folder adds the time prefix (14), a "_N"
#: number, and during a cross-volume copy ".", ".partial-" and the job ID (60 in all).
MAX_NAME_CHARS = 100
MAX_NAME_BYTES = 180
# Windows: rename across volumes. POSIX reports EXDEV.
_CROSS_DEVICE_WINERROR = 17


def safe_component(text, fallback):
    """One folder name that is valid on Windows and POSIX and cannot climb or hide."""
    name = _UNSAFE.sub("_", str(text)).strip().strip(".").rstrip(" ")
    name = _truncate_bytes(name[:MAX_NAME_CHARS], MAX_NAME_BYTES).rstrip(" .")
    if not name:
        return fallback
    if DEVICES.match(name):
        name = "_" + name
    return name


def _truncate_bytes(text, limit):
    size = 0
    for index, character in enumerate(text):
        size += len(character.encode("utf-8", "surrogatepass"))
        if size > limit:
            return text[:index]
    return text


def remove_staging(folder):
    """Delete a job's upload staging folder (staging/<id>) once the job will never run."""
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        pass
    except OSError as error:
        logging.warning("Removing the upload folder %s failed: %s", folder, error)


def _last_change(folder):
    """The newest modification time in a folder tree, 0 when it does not exist."""
    latest = 0.0
    for directory, _, names in os.walk(folder):
        for path in [directory, *(os.path.join(directory, name) for name in names)]:
            try:
                latest = max(latest, os.lstat(path).st_mtime)
            except FileNotFoundError:
                pass
    return latest


def unique_folder(parent, name):
    candidate, number = parent / name, 2
    while candidate.exists() or is_link(candidate):
        candidate = parent / f"{name}_{number}"
        number += 1
    return candidate


def _cross_device(error):
    return error.errno == errno.EXDEV or getattr(error, "winerror", None) == _CROSS_DEVICE_WINERROR


class Interrupted(Exception):
    """A stop request ended a copy part-way; the next start copies again.

    Deliberately not an OSError, so shutil.copytree does not collect it as a
    per-file error and carry on copying.
    """


#: Seconds between full checks for stale job records while nothing changes.
RECORD_BACKSTOP = 60


class Maintenance:
    def __init__(self, db, jobs, settings, supervisor_alive=lambda job: False):
        self.db, self.jobs, self.settings = db, jobs, settings
        self.supervisor_alive = supervisor_alive
        self.stop_event = threading.Event()
        self.thread = None
        self.failures = {}  # job id -> (attempts, next attempt monotonic time)
        self.record_failures = {}  # the same, for job records
        self._records_seen = None  # (activity mark, monotonic time) of the last full check

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, name="job-maintenance", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=30)

    def _loop(self):
        while not self.stop_event.is_set():
            self.run_once()
            self.stop_event.wait(INTERVAL)

    def run_once(self):
        steps = (
            self.expire_uploads,
            self.measure_running,
            self.measure_finished,
            self.relocate_finished,
            # After the move, so a finished job's record lands in its final folder.
            self.write_records,
            self.backup_if_due,
            self.archive_events,
            # Last: hashing large outputs must not hold up moves and backups.
            self.store_manifests,
        )
        for step in steps:
            try:
                step()
            except Exception:
                logging.exception("Maintenance step failed")

    # Job records ---------------------------------------------------------

    def write_records(self):
        """The record in each job folder whose job has had activity since."""
        from .records import BATCH, write_stale

        # Looking for stale records compares every job with its newest activity,
        # which grows with the number of jobs. Nothing can have gone stale while
        # no activity was added and no job changed, so that check is cheap and
        # the full one still runs every minute as a backstop.
        mark = self.db.rows(
            "SELECT (SELECT MAX(seq) FROM events) AS seq, COUNT(*) AS jobs, "
            "SUM(state='UPLOADING') AS uploading FROM jobs"
        )[0]
        mark = (mark["seq"], mark["jobs"], mark["uploading"])
        now = time.monotonic()
        seen = self._records_seen
        if (
            seen is not None
            and seen[0] == mark
            and now - seen[1] < RECORD_BACKSTOP
            and not self.record_failures
        ):
            return
        written = write_stale(self.db, self.settings, failures=self.record_failures)
        # A full batch may have left more behind, so the next pass looks again.
        self._records_seen = None if written >= BATCH else (mark, now)

    # Abandoned uploads ---------------------------------------------------

    def expire_uploads(self, now=None):
        """Cancel jobs whose upload has had no activity for UPLOAD_EXPIRY seconds.

        An abandoned upload otherwise counts toward its owner's queue limit and
        holds any job chained after it forever. Each chunk written updates a
        staging file's time, which is the activity measured.
        """
        now = time.time() if now is None else now
        cutoff = now - UPLOAD_EXPIRY
        rows = self.db.rows(
            "SELECT * FROM jobs WHERE state='UPLOADING' AND created_at<? ORDER BY created_at,id",
            (cutoff,),
        )
        for job in rows:
            if self.stop_event.is_set():
                return
            folder = work_directory(self.settings, job["work_root"], job["id"], staging=True)
            if _last_change(folder) >= cutoff:
                continue
            expired = 0
            with self.db.transaction() as c:
                # Checked again under the lock uploads write in, so none lands in between.
                if _last_change(folder) < cutoff:
                    expired = c.execute(
                        "UPDATE jobs SET state='CANCELLED',ended_at=?,reason='upload_expired',"
                        "force_run=0,force_actor=NULL,relocate=? WHERE id=? AND state='UPLOADING'",
                        (now, self.settings.relocates, job["id"]),
                    ).rowcount
                if expired:
                    self.db.event(
                        c, "job_upload_expired", job_id=job["id"], idle_hours=UPLOAD_EXPIRY // 3600
                    )
            if expired:
                remove_staging(folder.parent)

    # Disk usage ----------------------------------------------------------

    def _measure(self, job, floor=0.0):
        folder = work_directory(
            self.settings,
            job["work_root"],
            job["id"],
            archive_path=job["archive_path"],
        )
        # The stamp is the walk's start, not its end: a job that ends
        # while its folder is being walked has not been measured after
        # its end, and measure_finished must still give it its final one.
        started = time.time()
        measured = disk_usage(folder)
        with self.db.transaction() as c:
            c.execute(
                "UPDATE jobs SET disk_bytes=?,disk_measured_at=? WHERE id=?",
                (measured, max(started, floor), job["id"]),
            )

    def measure_running(self):
        # A running job's folder grows as the calculation writes, so it is
        # re-measured at most once a minute: the job lists then track the
        # growth without any list request ever walking a folder.
        rows = self.db.rows(
            "SELECT * FROM jobs WHERE state='RUNNING' "
            "AND (disk_measured_at IS NULL OR disk_measured_at<?) "
            "ORDER BY disk_measured_at,id LIMIT 100",
            (time.time() - MEASURE_INTERVAL,),
        )
        for job in rows:
            if self.stop_event.is_set():
                return
            self._measure(job)

    # Finished jobs -------------------------------------------------------

    def measure_finished(self):
        # An ended job's folder no longer changes, so once it has been
        # measured after its end the total is final and kept on the row,
        # instead of walking folders again on every list request.
        rows = self.db.rows(
            "SELECT * FROM jobs WHERE state IN ('DONE','FAILED','CANCELLED','LOST') "
            "AND (disk_measured_at IS NULL OR disk_measured_at<ended_at) "
            "ORDER BY ended_at,id LIMIT 100"
        )
        for job in rows:
            if self.stop_event.is_set():
                return
            # The stamp is floored at the job's end, so "measured after it
            # ended" holds by construction and the job is never picked again.
            self._measure(job, floor=job["ended_at"] or 0.0)

    def store_manifests(self):
        # Every ended job gets its result list here, once: the dispatcher
        # clears any list recorded while the job ran and never hashes, so
        # a large output cannot hold up dispatch. The stored list is then
        # served as-is. Hashing stops within one read when the server does.
        rows = self.db.rows(
            "SELECT * FROM jobs WHERE state IN ('DONE','FAILED','CANCELLED','LOST') "
            "AND manifest IS NULL ORDER BY ended_at,id LIMIT 100"
        )
        for job in rows:
            if self.stop_event.is_set():
                return
            folder = work_directory(
                self.settings,
                job["work_root"],
                job["id"],
                archive_path=job["archive_path"],
            )
            try:
                record = manifest_record(folder, stop=self.stop_event.is_set)
            except HashingStopped:
                return  # Stopping: the job keeps no list and is picked up next start.
            with self.db.transaction() as c:
                c.execute(
                    "UPDATE jobs SET manifest=? WHERE id=? AND manifest IS NULL",
                    (json.dumps(record), job["id"]),
                )

    def relocate_finished(self):
        if not self.settings.finished_dir:
            return
        rows = self.db.rows(
            "SELECT j.*,u.username,u.role AS owner_role FROM jobs j LEFT JOIN users u ON u.id=j.owner_id "
            "WHERE j.relocate=1 ORDER BY j.ended_at,j.id LIMIT 100"
        )
        for job in rows:
            if self.stop_event.is_set():
                return
            if job["state"] not in TERMINAL:
                continue
            attempts, due = self.failures.get(job["id"], (0, 0))
            if time.monotonic() < due or self.supervisor_alive(job):
                continue
            try:
                self.relocate(job)
                self.failures.pop(job["id"], None)
            except Interrupted:
                return  # Stopping: not a failure, and the job stays queued for the next start.
            except Exception as exc:
                attempts += 1
                logging.warning("Moving job %s failed: %s", job["id"], exc)
                if attempts >= MAX_ATTEMPTS:
                    self.failures.pop(job["id"], None)
                    self._finish(job, "", "job_move_failed", error=f"{type(exc).__name__}: {exc}")
                else:
                    self.failures[job["id"]] = (attempts, time.monotonic() + RETRY_SECONDS)

    def _finish(self, job, archive_path, event, **details):
        with self.db.transaction() as c:
            c.execute(
                "UPDATE jobs SET relocate=0,archive_path=? WHERE id=? AND relocate=1",
                (archive_path, job["id"]),
            )
            self.db.event(c, event, job_id=job["id"], **details)

    def folder_name(self, job):
        """<submission time>_<job name>, or the job name alone when the prefix is off.

        The submission time is the local time the job was reserved, so it is known
        from the start and matches when the user sent it, however long it ran.
        """
        name = safe_component(json.loads(job["spec"])["name"], "job")
        if not self.settings.finished_date_prefix:
            return name
        stamp = time.strftime(FOLDER_TIME_FORMAT, time.localtime(job["created_at"]))
        return f"{stamp}_{name}"

    def relocate(self, job):
        """Move one ended job's folder to <finished>/<user>/<submitted>_<job name>."""
        source = work_directory(self.settings, job["work_root"], job["id"])
        if job["archive_path"] or not source.is_dir():
            # Cancelled during upload, or already moved: nothing to move.
            with self.db.transaction() as c:
                c.execute("UPDATE jobs SET relocate=0 WHERE id=?", (job["id"],))
            return
        if is_link(source) or is_link(source.parent):
            self._finish(job, "", "job_move_skipped", reason="linked job folder")
            return
        base = self.settings.finished_root
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        if job["owner_role"] == DELETED_ROLE:
            owner = "deleted-users"  # The tombstone name is only an ID.
        else:
            owner = safe_component(job["username"] or "", "unknown-user")
        owner_dir = base / owner
        owner_dir.mkdir(exist_ok=True, mode=0o700)
        if is_link(owner_dir) or not owner_dir.resolve().is_relative_to(base):
            raise OSError(f"{owner_dir} is a link")
        name = self.folder_name(job)
        target = unique_folder(owner_dir, name)
        try:
            os.rename(source, target)
        except OSError as error:
            if not _cross_device(error):
                raise  # Such as a file still open: try again later.
            partial = owner_dir / f".{name}.partial-{job['id']}"
            shutil.rmtree(partial, ignore_errors=True)
            try:
                shutil.copytree(source, partial, symlinks=True, copy_function=self._copy_file)
                os.rename(partial, target)
            except BaseException:
                shutil.rmtree(partial, ignore_errors=True)
                raise
            # The copy is complete and in place; record it before removing the original.
            self._finish(job, str(target), "job_files_moved", destination=str(target))
            shutil.rmtree(source, ignore_errors=True)
        else:
            self._finish(job, str(target), "job_files_moved", destination=str(target))
        try:
            source.parent.rmdir()  # jobs/<id>, now empty
        except OSError:
            pass

    def _copy_file(self, source, target, *, follow_symlinks=True):
        """shutil.copy2 that gives way to a stop request, even inside a large file.

        A job's scratch folder can hold tens of gigabytes. Without this, stopping
        the server waited for the whole copy, past the window's wait.
        """
        if self.stop_event.is_set():
            raise Interrupted
        with open(source, "rb") as reader, open(target, "wb") as writer:
            while chunk := reader.read(COPY_CHUNK):
                if self.stop_event.is_set():
                    raise Interrupted
                writer.write(chunk)
        shutil.copystat(source, target)
        return target

    # Database backups ----------------------------------------------------

    def backups(self):
        folder = self.settings.backup_root
        if not folder.is_dir():
            return []
        found = [
            path
            for path in folder.iterdir()
            if path.name.startswith(BACKUP_PREFIX)
            and path.name.endswith(BACKUP_SUFFIX)
            and path.is_file()
            and not is_link(path)
        ]
        # Oldest first by time written: names of copies made in one second do not sort so.
        return sorted(found, key=lambda path: (path.stat().st_mtime, path.name))

    def backup_if_due(self):
        if not self.settings.db_backup:
            return None
        existing = self.backups()
        if (
            existing
            and time.time() - existing[-1].stat().st_mtime < self.settings.db_backup_hours * 3600
        ):
            return None
        return self.backup_now()

    def backup_now(self):
        """Write a consistent copy of server.db, then keep only the newest few."""
        folder = self.settings.backup_root
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if is_link(folder):
            raise OSError(f"{folder} is a link")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = folder / f"{BACKUP_PREFIX}{stamp}{BACKUP_SUFFIX}"
        number = 2
        while target.exists():
            target = folder / f"{BACKUP_PREFIX}{stamp}-{number}{BACKUP_SUFFIX}"
            number += 1
        partial = folder / f".{target.name}.partial"
        partial.unlink(missing_ok=True)
        try:
            destination = sqlite3.connect(partial)
            try:
                # The backup API copies a consistent snapshot even while jobs update it.
                with self.db.lock:
                    self.db.connection.backup(destination)
            finally:
                destination.close()
            if os.name != "nt":
                os.chmod(partial, 0o600)  # Holds password hashes and sessions.
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
        for old in self.backups()[: -self.settings.db_backup_keep]:
            old.unlink(missing_ok=True)
        return Path(target)

    # Activity log archive -----------------------------------------------

    def event_archives(self):
        folder = self.settings.event_archive_root
        if not folder.is_dir():
            return []
        return sorted(
            path
            for path in folder.iterdir()
            if path.name.startswith(EVENT_ARCHIVE_PREFIX)
            and path.name.endswith(BACKUP_SUFFIX)
            and path.is_file()
            and not is_link(path)
        )

    def event_cutoff(self, now=None):
        """The local time ``event_keep_months`` calendar months before ``now``."""
        moment = time.localtime(time.time() if now is None else now)
        months = moment.tm_year * 12 + moment.tm_mon - 1 - self.settings.event_keep_months
        year, month = divmod(months, 12)
        month += 1
        day = min(moment.tm_mday, calendar.monthrange(year, month)[1])
        return time.mktime(
            (year, month, day, moment.tm_hour, moment.tm_min, moment.tm_sec, 0, 0, -1)
        )

    def archive_events(self, now=None):
        """Move rows older than ``event_keep_months`` into events-YYYY-MM.db files.

        Rows are copied and committed to the archive before they are deleted here,
        and copying is keyed on ``seq``, so an interrupted pass only repeats work.
        Returns the number of rows moved.
        """
        cutoff = self.event_cutoff(now)
        moved = 0
        # Usually nothing is old enough: one row answers that, not a batch of them.
        oldest = self.db.rows("SELECT timestamp FROM events ORDER BY seq LIMIT 1")
        if not oldest or oldest[0]["timestamp"] >= cutoff:
            return 0
        while not self.stop_event.is_set():
            # Oldest first by seq, which uses the primary key rather than a scan.
            rows = self.db.rows("SELECT * FROM events ORDER BY seq LIMIT ?", (EVENT_BATCH,))
            old = []
            for row in rows:
                if row["timestamp"] >= cutoff:
                    break
                old.append(row)
            if not old:
                break
            by_month = {}
            for row in old:
                month = time.strftime("%Y-%m", time.localtime(row["timestamp"]))
                by_month.setdefault(month, []).append(row)
            for month, group in by_month.items():
                self._write_event_archive(month, group)
            with self.db.transaction() as c:
                c.execute(
                    "DELETE FROM events WHERE seq BETWEEN ? AND ?",
                    (old[0]["seq"], old[-1]["seq"]),
                )
            moved += len(old)
            if len(old) < len(rows):
                break
        return moved

    def _write_event_archive(self, month, rows):
        folder = self.settings.event_archive_root
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if is_link(folder):
            raise OSError(f"{folder} is a link")
        target = folder / f"{EVENT_ARCHIVE_PREFIX}{month}{BACKUP_SUFFIX}"
        if is_link(target):
            raise OSError(f"{target} is a link")
        connection = sqlite3.connect(target)
        try:
            connection.execute(EVENT_SCHEMA)
            connection.executemany(
                "INSERT OR IGNORE INTO events(seq,job_id,actor,timestamp,event,details) "
                "VALUES (:seq,:job_id,:actor,:timestamp,:event,:details)",
                rows,
            )
            connection.commit()
        finally:
            connection.close()
        if os.name != "nt":
            os.chmod(target, 0o600)
