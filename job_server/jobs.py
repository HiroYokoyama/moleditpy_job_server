import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

from .errors import reject
from .auth import Auth
from .files import contained, listing, manifest_record, manifest_stamp, open_regular, parse_manifest, sha256

TERMINAL = {"DONE", "FAILED", "CANCELLED", "LOST"}
#: The order the dispatcher takes waiting jobs in (force_run DESC, priority
#: DESC, created_at, id). The dispatcher, "jobs ahead" and the queue listing
#: all use it, so none can disagree with what actually runs next. Whole literal
#: statements, not spliced fragments, so a security scan can see they are fixed.
PENDING_IN_ORDER = (
    "SELECT * FROM jobs WHERE state='PENDING' "
    "ORDER BY force_run DESC,priority DESC,created_at,id"
)
#: Owners who recently ran a long job: a job of theirs that ran for at least
#: ``long_job_hours`` and ended within the last ``long_job_cooldown_hours``.
#: Parameters: (minimum run seconds, earliest end time).
_COOLDOWN_OWNERS = (
    "SELECT DISTINCT owner_id FROM jobs WHERE started_at IS NOT NULL "
    "AND ended_at IS NOT NULL AND ended_at-started_at>=? AND ended_at>=?"
)
#: The same order with ``fair_queue`` on: within each force/priority level,
#: owners take turns. Each owner's waiting jobs are numbered in submission
#: order, counting on from the jobs that owner already has running (held jobs
#: numbered apart, since the dispatcher skips them), and the queue takes every
#: owner's next job before anyone's following one, so one user's batch cannot
#: hold the queue ahead of everyone else. Owners cooling down after a long job
#: (_COOLDOWN_OWNERS) go after everyone else at the same force/priority level.
PENDING_IN_FAIR_ORDER = (
    "SELECT * FROM (SELECT p.*,ROW_NUMBER() OVER ("
    "PARTITION BY p.owner_id,p.force_run,p.priority,p.held ORDER BY p.created_at,p.id"
    ")+(SELECT count(*) FROM jobs r WHERE r.state='RUNNING' AND r.owner_id=p.owner_id)"
    " AS queue_turn,p.owner_id IN (" + _COOLDOWN_OWNERS + ") AS queue_cooldown"
    " FROM jobs p WHERE p.state='PENDING') "
    "ORDER BY force_run DESC,priority DESC,queue_cooldown,queue_turn,created_at,id"
)
_RUNNING_LISTING = (
    "SELECT j.*,u.username FROM jobs j LEFT JOIN users u ON u.id=j.owner_id "
    "WHERE j.state='RUNNING' ORDER BY j.started_at,j.id LIMIT 1000"
)
_WAITING_LISTING = (
    "SELECT j.*,u.username FROM jobs j LEFT JOIN users u ON u.id=j.owner_id "
    "WHERE j.state='PENDING' "
    "ORDER BY j.force_run DESC,j.priority DESC,j.created_at,j.id LIMIT 1000"
)
_WAITING_FAIR_LISTING = (
    "SELECT j.*,u.username FROM (" + PENDING_IN_FAIR_ORDER + ") j "
    "LEFT JOIN users u ON u.id=j.owner_id "
    "ORDER BY j.force_run DESC,j.priority DESC,j.queue_cooldown,j.queue_turn,j.created_at,j.id "
    "LIMIT 1000"
)


def cooldown_parameters(settings, now=None):
    """(minimum run seconds, earliest end time) for _COOLDOWN_OWNERS."""
    now = time.time() if now is None else now
    return (settings.long_job_hours * 3600, now - settings.long_job_cooldown_hours * 3600)


def pending_order(settings):
    """The statement and parameters listing waiting jobs in the order the dispatcher takes them."""
    if settings.fair_queue:
        return PENDING_IN_FAIR_ORDER, cooldown_parameters(settings)
    return PENDING_IN_ORDER, ()


def work_directory(settings, work_root, job_id, staging=False, archive_path=""):
    if archive_path and not staging:
        # Moved to the finished-jobs folder once the job ended.
        return Path(archive_path)
    root = Path(work_root) if work_root else settings.root
    if settings.execution_os == "wsl":
        from .executor.wsl import native_root

        root = native_root(settings)
    return root / ("staging" if staging else "jobs") / job_id / "work"


class Jobs:
    def __init__(self, db, settings, auth=None):
        self.db, self.settings = db, settings
        self.auth = auth if auth is not None else Auth(db, settings)
        for name in ("control", "logs"):
            (settings.root / name).mkdir(exist_ok=True, mode=0o700)
        # Together, because committing a job renames staging into jobs.
        for name in ("staging", "jobs"):
            (settings.job_root / name).mkdir(parents=True, exist_ok=True, mode=0o700)
        if settings.execution_os == "wsl":
            from .executor.wsl import native_root

            for name in ("staging", "jobs"):
                (native_root(settings) / name).mkdir(parents=True, exist_ok=True)

    def directory(self, job_id, staging=False):
        # Each job keeps the root it started in, so changing the setting cannot
        # lose earlier results or move a job while it is running.
        job = self.db.one("SELECT work_root,archive_path FROM jobs WHERE id=?", (job_id,))
        return work_directory(
            self.settings, job["work_root"] if job else "", job_id, staging,
            job["archive_path"] if job else "",
        )

    def authorize(self, job_id, principal):
        job = self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not job or (job["owner_id"] != principal["user_id"] and principal["role"] != "admin"):
            reject(404, "job_missing", "Job not found")
        return job

    def queue_ahead(self, job):
        """Waiting jobs the dispatcher considers before this one.

        Counted in the dispatcher's own order (pending_order). It is an upper
        bound on the wait in jobs, not a promise: a job ahead that waits on a
        dependency or on its owner's active limit is passed over.
        """
        if self.settings.fair_queue:
            # Turns depend on every owner's queue, so take the position from
            # the dispatcher's own listing instead of a single comparison.
            order = [row["id"] for row in self.db.rows(*pending_order(self.settings))]
            return order.index(job["id"]) if job["id"] in order else 0
        return self.db.one(
            """SELECT count(*) AS n FROM jobs WHERE state='PENDING' AND (
                   force_run>? OR (force_run=? AND (priority>? OR (priority=? AND (
                       created_at<? OR (created_at=? AND id<?))))))""",
            (
                job["force_run"], job["force_run"], job["priority"], job["priority"],
                job["created_at"], job["created_at"], job["id"],
            ),
        )["n"]

    def queue(self, principal):
        """The shared queue as every signed-in user may see it.

        Trusted users only share this server, so who is running or waiting
        and under which job name is visible to all of them; commands, files
        and output stay with each job's owner. Job IDs are given for one's
        own jobs only (an administrator sees all), since an ID is what
        every other request starts from.
        """
        admin = principal["role"] == "admin"

        def entry(row):
            spec = json.loads(row["spec"])
            mine = row["owner_id"] == principal["user_id"]
            return {
                "job_id": row["id"] if mine or admin else None,
                "name": spec["name"],
                "owner": row["username"] or "(deleted user)",
                "mine": mine,
                "cpus": spec["resources"]["cpus_per_task"],
                "memory_mb": spec["resources"]["memory_mb"],
                "priority": row["priority"],
            }

        running = [
            {**entry(row), "started_at": row["started_at"]}
            for row in self.db.rows(_RUNNING_LISTING)
        ]
        waiting = []
        for position, row in enumerate(
            self.db.rows(_WAITING_FAIR_LISTING, cooldown_parameters(self.settings))
            if self.settings.fair_queue else self.db.rows(_WAITING_LISTING), 1
        ):
            waiting.append({
                **entry(row),
                "position": position,
                "display_state": self.public(row)["display_state"],
                "force_run": bool(row["force_run"]),
                # Waits behind other users after its owner's long job.
                "cooldown": bool(row.get("queue_cooldown")),
            })
        return {
            "paused": self.db.metadata("paused") == "true",
            "running": running,
            "waiting": waiting,
        }

    def public(self, job):
        result = {k: v for k, v in job.items() if k not in {
            "work_root", "archive_path", "relocate", "pid", "process_started", "force_actor", "manifest"
        }}
        result["force_run"] = bool(result["force_run"])
        result["held"] = bool(result.get("held", 0))
        result["spec"] = json.loads(result["spec"])
        if result["state"] == "PENDING" and result["held"]:
            result["display_state"] = "HELD"
        elif result["state"] == "PENDING" and result["spec"]["after_job"]:
            predecessor = self.db.one(
                "SELECT state FROM jobs WHERE id=?", (result["spec"]["after_job"],)
            )
            if (
                predecessor["state"] in TERMINAL
                and predecessor["state"] != "DONE"
                and not result["spec"]["chain_any"]
            ):
                result["display_state"] = "BLOCKED"
            elif predecessor["state"] in TERMINAL:
                # The dependency is met; the job queues like any other.
                result["display_state"] = "QUEUED"
            else:
                result["display_state"] = "PENDING"
        elif result["state"] == "PENDING":
            result["display_state"] = "QUEUED"
        else:
            result["display_state"] = result["state"]
        if result["state"] == "PENDING":
            result["queue_ahead"] = self.queue_ahead(job)
        # What the job takes on disk, for the job lists. Maintenance keeps
        # a measured total on the row — refreshed at most once a minute
        # while the job runs, and measured one last time after it ends —
        # so a list request never walks a folder. Before the first
        # measurement the uploaded inputs are what is known; their sizes
        # are already recorded on the file rows, so the fallback is one
        # indexed sum instead of a folder walk.
        if job.get("disk_bytes") is not None:
            result["disk_bytes"] = job["disk_bytes"]
        else:
            row = self.db.one(
                "SELECT COALESCE(SUM(size),0) AS total FROM job_files "
                "WHERE job_id=? AND complete=1",
                (result["id"],),
            )
            result["disk_bytes"] = row["total"]
        result.pop("username", None)
        return result

    def missing(self, job_id):
        return [
            dict(row)
            for row in self.db.rows(
                "SELECT path,size,sha256 FROM job_files WHERE job_id=? AND complete=0", (job_id,)
            )
        ]

    def create(self, spec, principal, key):
        try:
            key = str(uuid.UUID(key))
        except (ValueError, TypeError, AttributeError):
            reject(400, "idempotency_required", "Idempotency-Key must be a UUID")
        specification = spec.model_dump()
        canonical = json.dumps(specification, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        owner = principal["user_id"]
        with self.db.transaction() as c:
            principal = self.auth.current(principal)
            old = c.execute(
                "SELECT * FROM idempotency_keys WHERE user_id=? AND key=?", (owner, key)
            ).fetchone()
            if old:
                if old["digest"] != digest:
                    reject(409, "idempotency_conflict", "Key already used for a different request")
                return {"id": old["job_id"], "missing_files": self.missing(old["job_id"])}
            if self.db.metadata("paused") == "true":
                reject(503, "queue_paused", "Queue is paused")
            if (
                spec.executor not in {"auto", self.settings.execution_os}
                or spec.resources.cpus_per_task > self.settings.cpus
                or spec.resources.memory_mb > self.settings.memory_mb
            ):
                reject(
                    422,
                    "unsupported_resources",
                    "Executor or requested resources exceed server capacity",
                )
            queued = c.execute(
                "SELECT count(*) FROM jobs WHERE owner_id=? AND state IN ('UPLOADING','PENDING')",
                (owner,),
            ).fetchone()[0]
            if queued >= self.settings.max_queued_per_user:
                reject(429, "queue_quota", "User queue quota exceeded")
            reserved = c.execute(
                "SELECT coalesce(sum(f.size),0) FROM job_files f JOIN jobs j ON j.id=f.job_id WHERE j.owner_id=?",
                (owner,),
            ).fetchone()[0]
            if (
                reserved + sum(file.size for file in spec.files)
                > self.settings.storage_quota_mb * 1024 * 1024
            ):
                reject(413, "storage_quota", "User input storage quota exceeded")
            if spec.after_job:
                predecessor = c.execute(
                    "SELECT owner_id FROM jobs WHERE id=?", (spec.after_job,)
                ).fetchone()
                if not predecessor or predecessor[0] != owner:
                    reject(404, "dependency_missing", "Dependency not found")
            job_id = str(uuid.uuid4())
            c.execute(
                "INSERT INTO jobs(id,owner_id,spec,state,created_at,work_root) "
                "VALUES (?,?,?,'UPLOADING',?,?)",
                (
                    job_id,
                    owner,
                    canonical,
                    time.time(),
                    str(self.settings.job_root) if self.settings.job_dir else "",
                ),
            )
            for file in spec.files:
                c.execute(
                    "INSERT INTO job_files VALUES (?,?,?,?,0)",
                    (job_id, file.path, file.size, file.sha256),
                )
            c.execute("INSERT INTO idempotency_keys VALUES (?,?,?,?)", (owner, key, job_id, digest))
            self.directory(job_id, True).mkdir(parents=True, mode=0o700)
            # A summary: the full specification (command, every file hash) is in the job row.
            summary = {
                "name": spec.name,
                "executor": specification.get("executor"),
                "cpus": spec.resources.cpus_per_task,
                "memory_mb": spec.resources.memory_mb,
                "walltime_seconds": spec.resources.walltime_seconds,
                "files": len(spec.files),
                "bytes": sum(f.size for f in spec.files),
            }
            if spec.after_job:
                summary["after_job"] = spec.after_job
            self.db.event(c, "job_created", owner, job_id, **summary)
        return {"id": job_id, "missing_files": self.missing(job_id)}

    def upload(self, job_id, relative, data, content_range, principal):
        with self.db.transaction() as c:
            principal = self.auth.current(principal)
            job = self.authorize(job_id, principal)
            if job["state"] != "UPLOADING":
                reject(409, "upload_closed", "Job no longer accepts uploads")
            file = c.execute(
                "SELECT * FROM job_files WHERE job_id=? AND path=?", (job_id, relative)
            ).fetchone()
            if not file:
                reject(404, "file_missing", "File is not in the manifest")
            start, end, total = 0, len(data) - 1, file["size"]
            if content_range is not None:
                match = re.fullmatch(
                    r"bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})", content_range
                )
                if not match:
                    reject(400, "invalid_range", "Invalid Content-Range")
                start, end, total = map(int, match.groups())
            if total != file["size"] or end - start + 1 != len(data) or start < 0 or end >= total:
                if not (total == 0 and not data and not content_range):
                    reject(400, "invalid_range", "Chunk length or total differs from manifest")
            path = contained(self.directory(job_id, True), relative, create=True)
            with open_regular(path, "r+b") as stream:
                stream.seek(0, os.SEEK_END)
                current = stream.tell()
                if start > current or (start < current and end >= current):
                    reject(409, "upload_offset", f"Resume at offset {current}")
                if start < current:
                    stream.seek(start)
                    if stream.read(len(data)) != data:
                        reject(409, "chunk_conflict", "Retry differs from stored chunk")
                else:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            complete = path.stat().st_size == total
            if complete and sha256(path) != file["sha256"]:
                # A corrupt complete input can be retransmitted from zero.
                with open_regular(path, "r+b") as stream:
                    stream.truncate(0)
                c.execute(
                    "UPDATE job_files SET complete=0 WHERE job_id=? AND path=?", (job_id, relative)
                )
                result = {"checksum_error": True}
            else:
                c.execute(
                    "UPDATE job_files SET complete=? WHERE job_id=? AND path=?",
                    (int(complete), job_id, relative),
                )
                result = {"offset": path.stat().st_size, "complete": complete}
        if result.get("checksum_error"):
            reject(409, "checksum_mismatch", "SHA-256 mismatch; resume at offset 0")
        return result

    def upload_status(self, job_id, principal):
        job = self.authorize(job_id, principal)
        result = []
        for file in self.db.rows("SELECT * FROM job_files WHERE job_id=?", (job_id,)):
            path = contained(self.directory(job_id, job["state"] == "UPLOADING"), file["path"])
            result.append({**file, "offset": path.stat().st_size if path.exists() else 0})
        return result

    def commit(self, job_id, principal):
        with self.db.transaction() as c:
            principal = self.auth.current(principal)
            job = self.authorize(job_id, principal)
            if job["state"] != "UPLOADING":
                if job["state"] in {"PENDING", "RUNNING"} | TERMINAL:
                    return self.public(job)
                reject(409, "invalid_state", "Job cannot be committed")
            staging = self.directory(job_id, True)
            work = self.directory(job_id)
            source = staging if staging.exists() else work
            for file in self.db.rows("SELECT * FROM job_files WHERE job_id=?", (job_id,)):
                path = contained(source, file["path"])
                if (
                    not path.exists()
                    or path.stat().st_size != file["size"]
                    or sha256(path) != file["sha256"]
                ):
                    reject(409, "incomplete_upload", "All manifest files must pass verification")
            work.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if staging.exists():
                staging.replace(work)
            c.execute("UPDATE jobs SET state='PENDING' WHERE id=?", (job_id,))
            self.db.event(c, "job_committed", principal["user_id"], job_id)
        return self.public(self.authorize(job_id, principal))

    def cancel(self, job_id, principal):
        with self.db.transaction() as c:
            principal = self.auth.current(principal)
            job = self.authorize(job_id, principal)
            if job["state"] in TERMINAL:
                return self.public(job)
            if job["state"] != "RUNNING":
                c.execute(
                    "UPDATE jobs SET state='CANCELLED',ended_at=?,cancel_requested=1,force_run=0,"
                    "force_actor=NULL,relocate=? WHERE id=?",
                    (time.time(), self.settings.relocates, job_id),
                )
            else:
                c.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
                control = self.settings.root / "control" / job_id
                control.mkdir(exist_ok=True)
                (control / "cancel").touch()
            self.db.event(c, "cancel_requested", principal["user_id"], job_id)
        return self.public(self.authorize(job_id, principal))

    def outputs(self, job_id, principal, digest=True):
        job = self.authorize(job_id, principal)
        folder = self.directory(job_id)
        if not digest:
            return listing(folder)
        # The stored manifest is served while the folder still matches its
        # stamp; when it has moved on — a running job's new output, a first
        # listing nobody recorded — the record is refreshed, reusing the
        # digests of the files that did not change, and stored again. A
        # listing therefore reads only what changed since the last one.
        stored = parse_manifest(job["manifest"])
        if stored and stored["stamp"] == manifest_stamp(folder):
            return stored["entries"]
        record = manifest_record(folder, stored)
        with self.db.transaction() as c:
            c.execute(
                "UPDATE jobs SET manifest=? WHERE id=? AND manifest IS ?",
                (json.dumps(record), job_id, job["manifest"]),
            )
        return record["entries"]
