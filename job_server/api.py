import ipaddress
import json
import re
import time
import uuid
from contextlib import asynccontextmanager
from socket import gethostname

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from starlette.exceptions import HTTPException

from . import PLUGIN_VERSION, gpus
from .auth import SHARED_ADDRESS_LIMIT, Auth
from .core import build_wrapper, check_log_name
from .db import Database
from .errors import ServerError, reject
from .files import DigestCache, contained, is_link, open_regular
from .instance import InstanceLock
from .jobs import Jobs
from .scheduler import Scheduler, host_usage
from .schemas import (
    Challenge,
    DependencyChange,
    Enrollment,
    ForceRun,
    Hold,
    JobResources,
    JobSpec,
    Login,
    NoteChange,
    OwnerChange,
    PasswordChange,
    PasswordReset,
    Pause,
    Priority,
    RoleChange,
    Token,
    UserCreate,
)
from .settings import Settings, normalize_theme_color, pc_description

#: A login name as Serve sends it: printable ASCII (RFC 2047 encodes the rest).
TAILSCALE_LOGIN = re.compile(r"[!-~]+")


def _whole_characters(data):
    """Return ``data`` without a UTF-8 character cut off at its end."""
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 != 0x80:
            needed = 4 if byte >= 0xF0 else 3 if byte >= 0xE0 else 2 if byte >= 0xC0 else 1
            return data[:-back] if needed > back else data
    return data


def create_app(settings=None, dispatch=True):
    settings = (settings or Settings()).validate()
    # This PC's name and fixed status line, reported with its status.
    hostname = gethostname()
    label = pc_description()
    config_file = settings.root / "settings.json"
    theme_cache = [
        config_file.stat().st_mtime_ns if config_file.is_file() else None,
        settings.theme_color,
    ]

    def current_theme_color():
        """Return the configured theme color, picking up live GUI color edits on disk."""
        try:
            mtime = config_file.stat().st_mtime_ns if config_file.is_file() else None
        except OSError:
            return settings.theme_color
        if mtime is None:
            return settings.theme_color
        if mtime != theme_cache[0]:
            try:
                raw = json.loads(config_file.read_text("utf-8")).get("theme_color", "")
                settings.theme_color = normalize_theme_color(raw)
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            theme_cache[0] = mtime
            theme_cache[1] = settings.theme_color
        return settings.theme_color
    db = Database(settings.root)
    auth = Auth(db, settings)
    jobs = Jobs(db, settings, auth)
    scheduler = Scheduler(db, jobs, settings)
    lock = InstanceLock(settings.root, port=settings.port)
    # A resumed download would otherwise read the whole result again.
    digests = DigestCache()
    host_usage()  # The first CPU reading only starts the measurement.

    @asynccontextmanager
    async def lifespan(app):
        lock.acquire()
        try:
            if dispatch:
                scheduler.start()
            yield
        finally:
            scheduler.stop()
            lock.release()
            db.close()

    app = FastAPI(
        title="MoleditPy Job Server",
        version=PLUGIN_VERSION,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.db, app.state.auth, app.state.jobs, app.state.scheduler = db, auth, jobs, scheduler
    app.state.settings = settings
    if settings.web_ui:
        web_root = Path(__file__).parent / "web"

        class WebAssets(StaticFiles):
            def lookup_path(self, path):
                try:
                    return super().lookup_path(path)
                except ValueError:
                    # Windows resolves a name of dots ("....") to a \\?\ path that
                    # cannot be compared with the web root: not a file here.
                    return "", None

        app.mount("/assets", WebAssets(directory=web_root), name="web-assets")

        @app.get("/", include_in_schema=False)
        def web_ui():
            return FileResponse(web_root / "index.html")

    def error_response(request, status, code, message):
        return JSONResponse(
            {
                "code": code,
                "message": message,
                "request_id": request.state.request_id,
                "api_version": "1",
                "server_version": PLUGIN_VERSION,
            },
            status_code=status,
        )

    @app.exception_handler(ServerError)
    async def server_error(request, exc):
        return error_response(request, exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return error_response(request, 400, "invalid_request", "Invalid fields or request schema")

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return error_response(request, exc.status_code, "http_error", str(exc.detail))

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        import logging

        logging.exception("Request failed: %s", request.state.request_id)
        return error_response(request, 500, "internal_error", "Internal server error")

    @app.middleware("http")
    async def boundary(request, call_next):
        request.state.request_id = str(uuid.uuid4())
        allowed_origins = {f"http://127.0.0.1:{settings.port}", f"http://localhost:{settings.port}"}
        if settings.lan_tls:
            allowed_origins.update(
                {f"https://127.0.0.1:{settings.tls_port}", f"https://localhost:{settings.tls_port}"}
            )
        allowed_origins.update(settings.connection_urls)
        if request.headers.get("origin") and request.headers["origin"] not in allowed_origins:
            return error_response(
                request, 403, "origin_forbidden", "Browser origins are not permitted"
            )
        if request.method in {"POST", "PUT"}:
            length = request.headers.get("content-length")
            cap = settings.max_chunk_bytes if request.method == "PUT" else settings.max_json_bytes
            if length is None or not length.isascii() or not length.isdecimal():
                return error_response(request, 400, "length_required", "Content-Length is required")
            # Compare digit counts before int(): attacker-controlled decimal strings
            # can exceed Python's conversion limit even within HTTP header limits.
            length = length.lstrip("0") or "0"
            if len(length) > len(str(cap)) or int(length) > cap:
                return error_response(
                    request, 413, "request_too_large", "Request exceeds configured size limit"
                )
            expected = int(length)
            # FastAPI can otherwise buffer an unbounded chunked body before validation.
            data = bytearray()
            async for chunk in request.stream():
                if len(data) + len(chunk) > expected:
                    return error_response(
                        request, 413, "request_too_large", "Request exceeds declared length"
                    )
                data.extend(chunk)
            if len(data) != expected:
                return error_response(
                    request, 400, "length_mismatch", "Body differs from Content-Length"
                )
            request._body = bytes(data)
        response = await call_next(request)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and response.status_code < 400:
            # Commits, releases and queue changes start jobs now, not at the next pass.
            scheduler.wake()
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-API-Version"] = "1"
        response.headers["X-Server-Version"] = PLUGIN_VERSION
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def principal(authorization: str | None = Header(default=None)):
        if not authorization or not authorization.startswith("Bearer "):
            reject(401, "unauthenticated", "Authentication required")
        return auth.principal(authorization[7:], allow_web=True)

    def enrollment(authorization: str | None = Header(default=None)):
        if not authorization or not authorization.startswith("Bearer "):
            reject(401, "unauthenticated", "Enrollment session required")
        return auth.principal(authorization[7:], scope="enrollment")

    def admin(p=Depends(principal)):
        return auth.admin(p)

    def client(request):
        return request.client.host if request.client else "unknown"

    def tailscale_user(request):
        """The Tailscale login Serve forwarded this request for, or None.

        Serve removes a client's own copy of the header before forwarding, but
        only a request that reached us through Serve went through it. Serve
        connects over loopback, so a direct LAN connection's header is ignored;
        on loopback any local program could still set it, so it is recorded as
        what the connection claimed, never trusted for access.
        """
        try:
            if not ipaddress.ip_address(client(request)).is_loopback:
                return None
        except ValueError:
            return None
        value = request.headers.get("tailscale-user-login", "").strip()
        if not value or len(value) > 256 or not TAILSCALE_LOGIN.fullmatch(value):
            return None
        return value

    def limited(request, subject):
        address = client(request)
        try:
            shared = ipaddress.ip_address(address).is_loopback
        except ValueError:
            shared = False
        if shared:
            # Behind Tailscale Serve every client arrives from loopback, so one
            # user's sign-ins must not use up everyone else's attempts.
            auth.rate_limit(f"{address} {subject}", (address, SHARED_ADDRESS_LIMIT))
        else:
            auth.rate_limit(address)

    prefix = "/api/v1"

    @app.get(prefix + "/health")
    def health():
        ready = getattr(app.state, "listeners_ready", lambda: True)()
        return {
            "status": "ok" if ready else "starting",
            "api_version": "1",
            "server_version": PLUGIN_VERSION,
            "hostname": hostname,
            # Unauthenticated on purpose: `status` and a first-time client
            # or agent should know what this PC is and what it is for
            # before signing in.
            "label": label,
            "description": settings.description,
            "theme_color": current_theme_color(),
        }

    @app.get(prefix + "/tls/ca")
    def public_ca():
        from .tls import ca_path, _read

        if not settings.lan_tls or not ca_path(settings).is_file():
            reject(404, "not_found", "Local HTTPS is not configured")
        from .trust import validate_ca
        from cryptography.hazmat.primitives import serialization

        certificate = validate_ca(_read(ca_path(settings)))
        return Response(
            certificate.public_bytes(serialization.Encoding.PEM),
            media_type="application/x-pem-file",
            headers={"Content-Disposition": 'attachment; filename="job-server-ca.pem"'},
        )

    @app.get(prefix + "/capabilities")
    def capabilities(p=Depends(principal)):
        return {
            "api_version": "1",
            "server_version": PLUGIN_VERSION,
            "hostname": hostname,
            "label": label,
            "server_id": db.metadata("server_id"),
            "execution_os": settings.execution_os,
            "enforcement": "advisory",
            "trusted_users_only": True,
            "features": [
                "idempotency",
                "resumable_upload",
                "range_download",
                "ed25519",
                "dependencies",
                "edit_dependencies",
                "queue_priority",
                "force_run",
                "hold",
                "edit_resources",
                "change_owner",
                "job_folders",
                "password_change",
                "job_notes",
                "job_numbers",
                "edit_running_resources",
                "job_records",
                "gpus",
            ],
            "max_chunk_bytes": settings.max_chunk_bytes,
            # A job whose work folder passes this is stopped, so clients can say so first.
            "storage_quota_mb": settings.storage_quota_mb,
            "resources": scheduler.resources(),
        }

    @app.post(prefix + "/auth/login")
    def login(body: Login, request: Request):
        limited(request, "user:" + body.username)
        return auth.login(
            body.username,
            body.password,
            address=client(request),
            tailscale_user=tailscale_user(request),
        )

    @app.post(prefix + "/auth/web-login")
    def web_login(body: Login, request: Request):
        if not settings.web_ui:
            reject(404, "not_found", "Web sign-in is disabled")
        limited(request, "user:" + body.username)
        return auth.login(
            body.username,
            body.password,
            web=True,
            address=client(request),
            tailscale_user=tailscale_user(request),
        )

    @app.post(prefix + "/auth/logout")
    def logout(p=Depends(principal)):
        auth.logout(p)
        return {"signed_out": True}

    @app.post(prefix + "/auth/devices", status_code=201)
    def devices(body: Enrollment, p=Depends(enrollment)):
        return auth.enroll(p, body.device_id, body.public_key)

    @app.post(prefix + "/auth/challenge")
    def challenge(body: Challenge, request: Request):
        limited(request, "device:" + body.device_id)
        return auth.challenge(
            body.device_id, address=client(request), tailscale_user=tailscale_user(request)
        )

    @app.post(prefix + "/auth/token")
    def token(body: Token, request: Request):
        limited(request, "device:" + body.device_id)
        return auth.token(
            body.device_id,
            body.nonce,
            body.signature,
            address=client(request),
            tailscale_user=tailscale_user(request),
        )

    @app.get(prefix + "/me")
    def me(p=Depends(principal)):
        return {
            "user_id": p["user_id"],
            "username": p["username"],
            "role": p["role"],
            "devices": db.rows(
                "SELECT id,created_at,revoked_at,last_access,last_address,last_tailscale_user "
                "FROM devices WHERE user_id=?",
                (p["user_id"],),
            ),
        }

    @app.post(prefix + "/me/password")
    def change_password(body: PasswordChange, request: Request, p=Depends(principal)):
        limited(request, "user:" + p["username"])
        return auth.change_password(
            p,
            body.current_password,
            body.new_password,
            revoke_devices=body.revoke_devices,
        )

    @app.post(prefix + "/me/devices", status_code=201)
    def add_device(body: Enrollment, p=Depends(principal)):
        return auth.enroll(p, body.device_id, body.public_key)

    @app.post(prefix + "/me/devices/{device_id}/revoke")
    def revoke_own(device_id: str, p=Depends(principal)):
        if not db.one("SELECT 1 FROM devices WHERE id=? AND user_id=?", (device_id, p["user_id"])):
            reject(404, "not_found", "Device not found")
        auth.revoke(device_id, p["user_id"], principal=p)
        return {"revoked": True}

    @app.post(prefix + "/jobs", status_code=201)
    def create_job(
        body: JobSpec, idempotency_key: str | None = Header(default=None), p=Depends(principal)
    ):
        try:
            spec = body.model_dump()
            build_wrapper(spec, "/job/work", settings.execution_os == "windows")
            check_log_name(spec)
        except ValueError as exc:
            reject(400, "invalid_command", str(exc))
        return jobs.create(body, p, idempotency_key)

    @app.get(prefix + "/jobs")
    def list_jobs(
        p=Depends(principal),
        offset: int = Query(0, ge=0, le=2**63 - 1),
        limit: int = Query(100, ge=1, le=1000),
    ):
        return jobs.numbered(
            db.rows(
                "SELECT * FROM jobs WHERE owner_id=? ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?",
                (p["user_id"], limit, offset),
            )
        )

    @app.get(prefix + "/browse")
    def browse_folders(
        p=Depends(principal),
        path: str = Query("", max_length=1061),
        offset: int = Query(0, ge=0, le=2**63 - 1),
        limit: int = Query(1000, ge=1, le=1000),
    ):
        from .browse import listing

        return listing(jobs, path, p, offset, limit)

    @app.get(prefix + "/browse/stat")
    def browse_stat(
        p=Depends(principal), path: str = Query("", max_length=1061), digest: bool = False
    ):
        from .browse import metadata

        return metadata(jobs, path, p, digest)

    @app.get(prefix + "/jobs/{job_id}/archive")
    def download_folder(job_id: str, p=Depends(principal), path: str = Query("", max_length=1024)):
        from .browse import archive
        from starlette.background import BackgroundTask

        stream = archive(jobs, job_id + ("/" + path if path else ""), p)

        def chunks():
            try:
                while data := stream.read(1024 * 1024):
                    yield data
            finally:
                stream.close()

        return StreamingResponse(
            chunks(),
            media_type="application/zip",
            background=BackgroundTask(stream.close),
            headers={"Content-Disposition": 'attachment; filename="job-folder.zip"'},
        )

    @app.get(prefix + "/jobs/{job_id}")
    def get_job(job_id: str, p=Depends(principal)):
        return jobs.public(jobs.authorize(job_id, p))

    @app.get(prefix + "/jobs/{job_id}/uploads")
    def upload_status(job_id: str, p=Depends(principal)):
        return jobs.upload_status(job_id, p)

    @app.put(prefix + "/jobs/{job_id}/files/{path:path}")
    async def upload(job_id: str, path: str, request: Request, p=Depends(principal)):
        data = await request.body()
        # Filesystem/SQLite work belongs on a worker thread, never the event loop.
        from starlette.concurrency import run_in_threadpool

        return await run_in_threadpool(
            jobs.upload, job_id, path, data, request.headers.get("content-range"), p
        )

    @app.post(prefix + "/jobs/{job_id}/commit")
    def commit(job_id: str, p=Depends(principal)):
        return jobs.commit(job_id, p)

    @app.post(prefix + "/jobs/{job_id}/hold")
    def hold(job_id: str, body: Hold, p=Depends(principal)):
        """Keep a waiting job from starting, or let it go again; its owner or an administrator."""
        with db.transaction() as c:
            # Rechecked under the write lock, like every job mutation: a logout,
            # revocation or disable that completed meanwhile must win.
            p = auth.current(p)
            job = jobs.authorize(job_id, p)
            if job["state"] != "PENDING":
                reject(409, "job_not_pending", "Only a waiting job can be held or released")
            c.execute("UPDATE jobs SET held=? WHERE id=?", (int(body.held), job_id))
            db.event(c, "job_hold_changed", p["user_id"], job_id, held=body.held)
        return jobs.public(jobs.authorize(job_id, p))

    @app.post(prefix + "/jobs/{job_id}/note")
    def set_note(job_id: str, body: NoteChange, p=Depends(principal)):
        """Replace a job's note, such as a revised expected run time; its owner or an administrator.

        Any state: a note is only read by people, so a finished job may be
        annotated too.
        """
        with db.transaction() as c:
            p = auth.current(p)
            job = jobs.authorize(job_id, p)
            spec = json.loads(job["spec"])
            previous = spec.get("note", "")
            spec["note"] = body.note
            c.execute("UPDATE jobs SET spec=? WHERE id=?", (json.dumps(spec), job_id))
            db.event(c, "job_note_changed", p["user_id"], job_id, previous=previous, note=body.note)
        return jobs.public(jobs.authorize(job_id, p))

    @app.post(prefix + "/jobs/{job_id}/dependency")
    def set_dependency(job_id: str, body: DependencyChange, p=Depends(principal)):
        """Set, change or clear a waiting job's predecessor (after_job) and chain_any."""
        with db.transaction() as c:
            p = auth.current(p)
            job = jobs.authorize(job_id, p)
            if job["state"] != "PENDING":
                reject(
                    409,
                    "job_not_pending",
                    "Only a waiting job can change its dependency",
                )
            after_job = (body.after_job or "").strip() or None
            chain_any = bool(body.chain_any) if after_job else False
            if after_job is not None:
                if after_job == job_id:
                    reject(422, "dependency_cycle", "A job cannot wait for itself")
                predecessor = c.execute(
                    "SELECT id,owner_id,spec FROM jobs WHERE id=?", (after_job,)
                ).fetchone()
                if not predecessor or (
                    p["role"] != "admin" and predecessor["owner_id"] != p["user_id"]
                ):
                    reject(404, "dependency_missing", "Dependency not found")
                seen = {job_id, after_job}
                next_id = json.loads(predecessor["spec"]).get("after_job")
                while next_id:
                    if next_id in seen:
                        reject(
                            422,
                            "dependency_cycle",
                            "A job cannot form a dependency cycle",
                        )
                    seen.add(next_id)
                    row = c.execute("SELECT spec FROM jobs WHERE id=?", (next_id,)).fetchone()
                    if not row:
                        break
                    next_id = json.loads(row["spec"]).get("after_job")
            spec = json.loads(job["spec"])
            previous_after = spec.get("after_job")
            previous_chain = bool(spec.get("chain_any", False))
            spec["after_job"] = after_job
            spec["chain_any"] = chain_any
            c.execute("UPDATE jobs SET spec=? WHERE id=?", (json.dumps(spec), job_id))
            db.event(
                c,
                "job_dependency_changed",
                p["user_id"],
                job_id,
                previous_after_job=previous_after,
                previous_chain_any=previous_chain,
                after_job=after_job,
                chain_any=chain_any,
            )
        return jobs.public(jobs.authorize(job_id, p))

    @app.post(prefix + "/jobs/{job_id}/cancel", status_code=202)
    def cancel(job_id: str, p=Depends(principal)):
        return jobs.cancel(job_id, p)

    @app.get(prefix + "/jobs/{job_id}/log")
    def log(
        job_id: str,
        p=Depends(principal),
        offset: int = Query(0, ge=0, le=2**63 - 1),
        limit: int = Query(65536, ge=1, le=1048576),
    ):
        jobs.authorize(job_id, p)
        path = jobs.directory(job_id) / "job.log"
        if not path.exists():
            return {"offset": offset, "next_offset": offset, "text": ""}
        if is_link(path) or is_link(path.parent):
            reject(400, "unsafe_file", "Linked logs are forbidden")
        with open_regular(path) as stream:
            import os

            size = os.fstat(stream.fileno()).st_size
            stream.seek(offset)
            data = stream.read(limit)
        # Readers join pieces as text, so a character split between two pieces is left
        # for the next one instead of decoding as two replacement characters.
        whole = _whole_characters(data)
        if whole or offset + len(data) >= size:
            data = whole
        return {
            "offset": offset,
            "next_offset": offset + len(data),
            "text": data.decode("utf-8", errors="replace"),
            "size": size,
        }

    @app.get(prefix + "/jobs/{job_id}/files")
    def outputs(job_id: str, p=Depends(principal), digest: bool = True):
        return jobs.outputs(job_id, p, digest=digest)

    @app.get(prefix + "/jobs/{job_id}/files/{path:path}")
    def download(job_id: str, path: str, request: Request, p=Depends(principal)):
        jobs.authorize(job_id, p)
        target = contained(jobs.directory(job_id), path, readable=True)
        range_header = request.headers.get("range")
        match = None
        if range_header is not None:
            match = re.fullmatch(r"bytes=([0-9]{1,19})-([0-9]{0,19})", range_header)
            if not match:
                reject(416, "invalid_range", "Only a single explicit byte range is supported")
        stream = open_regular(target)
        import os

        try:
            info = os.fstat(stream.fileno())
            size = info.st_size
            start, end = 0, size - 1
            if match:
                start = int(match.group(1))
                end = min(size - 1, int(match.group(2))) if match.group(2) else size - 1
                if start >= size or end < start:
                    reject(416, "invalid_range", "Range is outside file")
            # Invalid ranges must not force hashing a potentially large result.
            # The digest covers [0, size) of this descriptor, the snapshot whose
            # length is sent, so a file a running job is still writing verifies.
            digest = digests.digest(stream, info, reuse=bool(match))
        except BaseException:
            stream.close()
            raise
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(max(0, end - start + 1)),
            "X-SHA256": digest,
            "ETag": '"' + digest + '"',
        }
        if range_header:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"

        def chunks():
            try:
                stream.seek(start)
                remaining = max(0, end - start + 1)
                while remaining:
                    data = stream.read(min(1048576, remaining))
                    if not data:
                        break
                    remaining -= len(data)
                    yield data
            finally:
                stream.close()

        return StreamingResponse(
            chunks(),
            status_code=206 if range_header else 200,
            media_type="application/octet-stream",
            headers=headers,
        )

    @app.get(prefix + "/queue")
    def queue(p=Depends(principal)):
        return jobs.queue(p)

    @app.get(prefix + "/system/resources")
    def resources(p=Depends(principal)):
        # The PC's name rides along: monitors already poll this endpoint
        # for the host's state, so they need no second request.
        return {
            **scheduler.resources(),
            **host_usage(),
            "gpu_usage": gpus.readings(),
            "hostname": hostname,
            "label": label,
        }

    @app.get(prefix + "/system/resources/history")
    def resource_history(p=Depends(principal), since: float = Query(0.0, ge=0.0, le=1e11)):
        return scheduler.history.since(since)

    @app.get(prefix + "/admin/jobs")
    def all_jobs(
        p=Depends(admin),
        offset: int = Query(0, ge=0, le=2**63 - 1),
        limit: int = Query(100, ge=1, le=1000),
    ):
        return jobs.numbered(
            db.rows(
                "SELECT * FROM jobs ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            )
        )

    @app.get(prefix + "/admin/users")
    def users(p=Depends(admin)):
        return db.rows(
            "SELECT id,username,role,enabled,created_at FROM users WHERE role<>'deleted' "
            "ORDER BY username"
        )

    @app.get(prefix + "/admin/devices")
    def all_devices(p=Depends(admin)):
        return db.rows(
            "SELECT id,user_id,created_at,revoked_at,last_access,last_address,last_tailscale_user "
            "FROM devices ORDER BY created_at"
        )

    @app.post(prefix + "/admin/users", status_code=201)
    def create_user(body: UserCreate, p=Depends(admin)):
        return auth.create_user(body.username, body.password, body.role, principal=p)

    @app.post(prefix + "/admin/users/{user_id}/disable")
    def disable_user(user_id: str, p=Depends(admin)):
        auth.set_enabled(user_id, False, p)
        return {"disabled": True}

    @app.post(prefix + "/admin/users/{user_id}/enable")
    def enable_user(user_id: str, p=Depends(admin)):
        auth.set_enabled(user_id, True, p)
        return {"enabled": True}

    @app.post(prefix + "/admin/users/{user_id}/password")
    def reset_password(user_id: str, body: PasswordReset, p=Depends(admin)):
        return auth.reset_password(
            user_id,
            body.new_password,
            principal=p,
            revoke_devices=body.revoke_devices,
        )

    @app.delete(prefix + "/admin/users/{user_id}")
    def delete_user(user_id: str, p=Depends(admin)):
        return auth.delete_user(user_id, p)

    @app.post(prefix + "/admin/users/{user_id}/role")
    def change_role(user_id: str, body: RoleChange, p=Depends(admin)):
        auth.set_role(user_id, body.role, p)
        return {"role": body.role}

    @app.post(prefix + "/admin/devices/{device_id}/revoke")
    def revoke_device(device_id: str, p=Depends(admin)):
        auth.revoke(device_id, p["user_id"], principal=p)
        return {"revoked": True}

    @app.post(prefix + "/admin/queue/pause")
    def pause(body: Pause, p=Depends(admin)):
        with db.transaction() as c:
            auth.admin(p)
            c.execute("UPDATE metadata SET value=? WHERE key='paused'", (json.dumps(body.paused),))
            db.event(c, "queue_pause", p["user_id"], paused=body.paused)
        return scheduler.resources()

    @app.post(prefix + "/admin/jobs/{job_id}/priority")
    def priority(job_id: str, body: Priority, p=Depends(admin)):
        with db.transaction() as c:
            auth.admin(p)
            job = jobs.authorize(job_id, p)
            if job["state"] != "PENDING":
                reject(409, "job_not_pending", "Only committed pending jobs can change priority")
            c.execute("UPDATE jobs SET priority=? WHERE id=?", (body.priority, job_id))
            db.event(
                c,
                "job_priority_changed",
                p["user_id"],
                job_id,
                previous=job["priority"],
                priority=body.priority,
            )
        return jobs.public(jobs.authorize(job_id, p))

    @app.post(prefix + "/admin/jobs/{job_id}/resources")
    def job_resources(job_id: str, body: JobResources, p=Depends(admin)):
        """Change what a waiting or running job reserves, such as to correct a mistaken request.

        Each value must still fit the server's budget. For a running job the
        new reservation counts at once — it is bookkeeping only (enforcement
        is advisory), so the process itself is not touched — and raising it
        may leave the running jobs over the budget for a while, as a forced
        job can; waiting jobs then hold back until enough is free.
        """
        with db.transaction() as c:
            auth.admin(p)
            job = jobs.authorize(job_id, p)
            if job["state"] not in {"PENDING", "RUNNING"}:
                reject(
                    409,
                    "job_not_active",
                    "Only a waiting or running job can change its reservation",
                )
            if body.cpus_per_task > settings.cpus or body.memory_mb > settings.memory_mb:
                reject(
                    422,
                    "unsupported_resources",
                    "The reservation exceeds the server's CPU or memory budget",
                )
            if body.gpus is not None and body.gpus > settings.gpus:
                reject(
                    422, "unsupported_resources", "The reservation exceeds the server's GPU budget"
                )
            spec = json.loads(job["spec"])
            previous = dict(spec["resources"])
            # A running job's devices were fixed in its environment at start;
            # a new count could not reach the process, only the bookkeeping.
            if (
                body.gpus is not None
                and job["state"] == "RUNNING"
                and body.gpus != spec["resources"].get("gpus", 0)
            ):
                reject(409, "job_running", "A running job's GPUs cannot change")
            spec["resources"].update(cpus_per_task=body.cpus_per_task, memory_mb=body.memory_mb)
            if body.gpus is not None:
                spec["resources"]["gpus"] = body.gpus
            c.execute("UPDATE jobs SET spec=? WHERE id=?", (json.dumps(spec), job_id))
            db.event(
                c,
                "job_resources_changed",
                p["user_id"],
                job_id,
                previous=previous,
                resources=spec["resources"],
                state=job["state"],
            )
        return jobs.public(jobs.authorize(job_id, p))

    @app.post(prefix + "/admin/jobs/{job_id}/owner")
    def change_owner(job_id: str, body: OwnerChange, p=Depends(admin)):
        """Hand a submitted job to another user, such as one an administrator sent for them.

        Who may see the job and whose running limit it counts against follow
        the owner. A finished job already moved stays in the folder it was
        moved to; one not yet moved goes to its new owner's folder.
        """
        from .auth import DELETED_ROLE

        with db.transaction() as c:
            auth.admin(p)
            job = jobs.authorize(job_id, p)
            if job["state"] == "UPLOADING":
                reject(409, "job_uploading", "Wait until the job's files are uploaded")
            user = c.execute(
                "SELECT id,role,enabled FROM users WHERE id=?", (body.user_id,)
            ).fetchone()
            if not user or user[1] == DELETED_ROLE or not user[2]:
                reject(422, "invalid_owner", "Choose an enabled user")
            if user[0] != job["owner_id"]:
                c.execute("UPDATE jobs SET owner_id=? WHERE id=?", (user[0], job_id))
                db.event(
                    c,
                    "job_owner_changed",
                    p["user_id"],
                    job_id,
                    previous=job["owner_id"],
                    owner=user[0],
                )
        return jobs.public(jobs.authorize(job_id, p))

    @app.post(prefix + "/admin/jobs/{job_id}/force-run")
    def force_run(job_id: str, body: ForceRun, p=Depends(admin)):
        with db.transaction() as c:
            auth.admin(p)
            job = jobs.authorize(job_id, p)
            if job["state"] != "PENDING":
                reject(409, "job_not_pending", "Only committed pending jobs can request force run")
            c.execute(
                "UPDATE jobs SET force_run=?,force_actor=? WHERE id=?",
                (int(body.force_run), p["user_id"] if body.force_run else None, job_id),
            )
            db.event(c, "job_force_run_requested", p["user_id"], job_id, force_run=body.force_run)
        return jobs.public(jobs.authorize(job_id, p))

    @app.post(prefix + "/admin/jobs/{job_id}/mark-lost")
    def mark_lost(job_id: str, p=Depends(admin)):
        """Release a job the server cannot follow any more, such as after a reboot."""
        with db.transaction() as c:
            auth.admin(p)
            job = jobs.authorize(job_id, p)
            if job["state"] != "RUNNING" or not job["reason"].startswith("NEEDS_RECHECK"):
                reject(
                    409,
                    "job_not_stuck",
                    "Only a job flagged as needing a recheck can be marked lost",
                )
            if scheduler.supervisor_alive(job):
                reject(409, "job_still_supervised", "This job's supervisor is still running")
            c.execute(
                "UPDATE jobs SET state='LOST',ended_at=?,reason=?,relocate=? "
                "WHERE id=? AND state='RUNNING'",
                (time.time(), "Marked lost by an administrator", settings.relocates, job_id),
            )
            db.event(c, "job_marked_lost", p["user_id"], job_id, previous_reason=job["reason"])
        return jobs.public(jobs.authorize(job_id, p))

    @app.post(prefix + "/admin/jobs/move-finished")
    def move_finished(p=Depends(admin)):
        """Queue jobs that ended earlier, and were never moved, for the finished-jobs folder."""
        if not settings.finished_dir:
            reject(
                409, "finished_dir_unset", "Set a finished jobs folder and restart the server first"
            )
        with db.transaction() as c:
            auth.admin(p)
            queued = c.execute(
                "UPDATE jobs SET relocate=1 WHERE state IN ('DONE','FAILED','CANCELLED','LOST') "
                "AND archive_path='' AND relocate=0"
            ).rowcount
            db.event(c, "move_finished_requested", p["user_id"], queued=queued)
        return {"queued": queued, "destination": str(settings.finished_root)}

    @app.post(prefix + "/admin/jobs/write-records")
    def write_records(p=Depends(admin)):
        """Queue every job for its record to be written into its folder again.

        For jobs from before records existed, and folders whose record was
        deleted. The maintenance thread writes them a batch at a time, so a
        server with thousands of jobs answers at once and keeps dispatching.
        """
        with db.transaction() as c:
            auth.admin(p)
            queued = c.execute("UPDATE jobs SET record_seq=0 WHERE state<>'UPLOADING'").rowcount
            db.event(c, "write_records_requested", p["user_id"], queued=queued)
        return {"queued": queued}

    @app.get(prefix + "/admin/events")
    def events(
        p=Depends(admin),
        after: int = Query(0, ge=0, le=2**63 - 1),
        newest: int = Query(0, ge=0, le=1000),
    ):
        if newest:
            return db.rows("SELECT * FROM events ORDER BY seq DESC LIMIT ?", (newest,))
        return db.rows("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT 1000", (after,))

    @app.post(prefix + "/admin/shutdown", status_code=202)
    def shutdown(p=Depends(admin)):
        callback = getattr(app.state, "shutdown", None)
        if callback is None:
            reject(503, "shutdown_unavailable", "Process lifecycle is managed externally")
        with db.transaction() as c:
            auth.admin(p)
            db.event(c, "daemon_stop", p["user_id"])
        callback()
        return {"stopping": True, "running_jobs": "preserved"}

    return app
