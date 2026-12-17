"""Attack sweeps kept from the 0.8.1 penetration test.

Each test plays an attacker against the HTTP API: no credentials, another
user's credentials, or an ordinary user reaching for administration. They
assert the refusal, and that a marker planted outside the job never comes back.
"""

import base64
import hashlib
import io
import os
import subprocess
import time
import uuid
import zipfile

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from job_server.auth import signing_message

from .conftest import enroll, reserve
from .test_queue_controls import pending

# CI runs these in their own job (-m penetration), apart from the ordinary tests.
pytestmark = pytest.mark.penetration
API = "/api/v1"
MARKER = b"PENTEST-SECRET-OUTSIDE-THE-JOB"
KEY = base64.b64encode(b"\x01" * 32).decode()


def committed_job(client, identity, files=None):
    """A committed job whose work folder holds a result and a nested result."""
    files = {"in.txt": b"hello"} if files is None else files
    response = reserve(
        client,
        identity,
        files=[
            {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in files.items()
        ],
    )
    assert response.status_code == 201, response.text
    job = response.json()["id"]
    for name, data in files.items():
        uploaded = client.put(
            f"{API}/jobs/{job}/files/{name}",
            content=data,
            headers={
                **identity["headers"],
                "Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}",
            },
        )
        assert uploaded.status_code == 200, uploaded.text
    assert client.post(f"{API}/jobs/{job}/commit", headers=identity["headers"]).status_code == 200
    work = client.app.state.jobs.directory(job)
    (work / "out.txt").write_bytes(b"result")
    (work / "sub").mkdir()
    (work / "sub" / "n.txt").write_bytes(b"nested")
    # work is <root>/jobs/<id>/work, so the marker sits three levels up.
    (client.app.state.settings.root / "secret.txt").write_bytes(MARKER)
    return job


def call(client, method, path, headers=None, json=None):
    return client.request(method, API + path, headers=headers, json=json)


NOBODY = "00000000-0000-0000-0000-000000000000"
PROTECTED = [
    ("GET", "/capabilities", None),
    ("GET", "/me", None),
    ("GET", "/jobs", None),
    ("GET", "/browse", None),
    ("GET", "/browse/stat", None),
    ("GET", "/system/resources", None),
    ("GET", "/system/resources/history", None),
    ("GET", "/queue", None),
    ("GET", "/admin/jobs", None),
    ("GET", "/admin/users", None),
    ("GET", "/admin/devices", None),
    ("GET", "/admin/events", None),
    ("POST", "/jobs", {"command": "whoami"}),
    ("POST", "/auth/logout", {}),
    ("POST", "/me/password", {"current_password": "a-password", "new_password": "b-password"}),
    ("POST", "/me/devices", {"device_id": str(uuid.uuid4()), "public_key": KEY}),
    ("POST", "/auth/devices", {"device_id": str(uuid.uuid4()), "public_key": KEY}),
    ("POST", "/admin/users", {"username": "evil", "password": "evil-password", "role": "admin"}),
    ("POST", "/admin/queue/pause", {"paused": True}),
    ("POST", "/admin/shutdown", {}),
    ("POST", "/admin/users/00000000-0000-0000-0000-000000000000/disable", {}),
    ("POST", "/admin/users/00000000-0000-0000-0000-000000000000/role", {"role": "admin"}),
    ("DELETE", "/admin/users/00000000-0000-0000-0000-000000000000", None),
    # Added by the 0.13.2 penetration test: every route that names a job, and the newer controls.
    ("GET", f"/jobs/{NOBODY}", None),
    ("GET", f"/jobs/{NOBODY}/log", None),
    ("GET", f"/jobs/{NOBODY}/files", None),
    ("GET", f"/jobs/{NOBODY}/files/out.txt", None),
    ("GET", f"/jobs/{NOBODY}/archive", None),
    ("GET", f"/jobs/{NOBODY}/uploads", None),
    ("POST", f"/jobs/{NOBODY}/commit", {}),
    ("POST", f"/jobs/{NOBODY}/cancel", {}),
    ("POST", f"/jobs/{NOBODY}/hold", {"held": True}),
    ("POST", f"/me/devices/{NOBODY}/revoke", {}),
    ("POST", f"/admin/users/{NOBODY}/enable", {}),
    ("POST", f"/admin/users/{NOBODY}/password", {"new_password": "b-password"}),
    ("POST", f"/admin/devices/{NOBODY}/revoke", {}),
    ("POST", f"/admin/jobs/{NOBODY}/priority", {"priority": 1}),
    ("POST", f"/admin/jobs/{NOBODY}/resources", {"cpus_per_task": 0, "memory_mb": 0}),
    ("POST", f"/admin/jobs/{NOBODY}/force-run", {"force_run": True}),
    ("POST", f"/admin/jobs/{NOBODY}/owner", {"user_id": NOBODY}),
    ("POST", f"/admin/jobs/{NOBODY}/mark-lost", {}),
    ("POST", "/admin/jobs/move-finished", {}),
]


@pytest.mark.parametrize(
    ("method", "path", "body"), PROTECTED, ids=[f"{m} {p}" for m, p, _ in PROTECTED]
)
def test_protected_endpoint_refuses_anonymous_caller(client, method, path, body):
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    assert call(client, method, path, headers, body).status_code == 401
    assert not client.app.state.db.rows("SELECT 1 FROM users")


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", API + "/openapi.json"])
def test_api_schema_is_not_published(client, path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize(
    "carrier",
    [
        "empty",
        "scheme_only",
        "oversized",
        "basic",
        "prefixed",
        "double_scheme",
        "lowercase_scheme",
        "cookie",
        "custom_header",
        "query",
    ],
)
def test_token_is_accepted_only_as_a_bearer_header(client, alice, carrier):
    token = alice["headers"]["Authorization"][7:]
    assert client.get(API + "/me", headers=alice["headers"]).status_code == 200
    headers, query = {}, ""
    if carrier == "empty":
        headers = {"Authorization": "Bearer "}
    elif carrier == "scheme_only":
        headers = {"Authorization": "Bearer"}
    elif carrier == "oversized":
        headers = {"Authorization": "Bearer " + "A" * 300}
    elif carrier == "basic":
        headers = {
            "Authorization": "Basic " + base64.b64encode(b"alice:" + token.encode()).decode()
        }
    elif carrier == "prefixed":
        headers = {"Authorization": "Bearer x" + token}
    elif carrier == "double_scheme":
        headers = {"Authorization": "Bearer Bearer " + token}
    elif carrier == "lowercase_scheme":
        headers = {"Authorization": "bearer " + token}
    elif carrier == "cookie":
        headers = {"Cookie": f"token={token}; access_token={token}"}
    elif carrier == "custom_header":
        headers = {"X-Api-Key": token, "X-Auth-Token": token}
    else:
        query = f"?token={token}&access_token={token}"
    assert client.get(API + "/me" + query, headers=headers).status_code == 401


def test_token_scopes_do_not_cross(client, alice):
    device = {"device_id": str(uuid.uuid4()), "public_key": KEY}
    # A used enrollment session is gone, and was never an API token.
    assert client.get(API + "/jobs", headers=alice["enrollment"]).status_code == 401
    # An access token cannot use the enrollment endpoint.
    assert (
        client.post(API + "/auth/devices", headers=alice["headers"], json=device).status_code == 401
    )
    web = client.post(
        API + "/auth/web-login", json={"username": "alice", "password": "example-password-123"}
    ).json()
    web_headers = {"Authorization": "Bearer " + web["token"]}
    assert client.get(API + "/me", headers=web_headers).status_code == 200
    # A browser session cannot turn itself into a persistent device.
    assert client.post(API + "/me/devices", headers=web_headers, json=device).status_code == 403
    assert client.post(API + "/auth/devices", headers=web_headers, json=device).status_code == 401
    assert client.post(API + "/auth/logout", headers=web_headers).status_code == 200
    assert client.get(API + "/me", headers=web_headers).status_code == 401


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "null",
        "http://127.0.0.1:8766.evil.example",
        "https://127.0.0.1:8766",
        "http://127.0.0.1:8766/",
        "http://LOCALHOST:8766",
        "file://",
        "http://localhost:8766@evil.example",
        "http://127.0.0.1:1",
    ],
)
def test_foreign_browser_origin_is_refused_without_cors_headers(client, origin):
    port = client.app.state.settings.port
    origin = origin.replace("8766", str(port))
    for response in (
        client.get(API + "/health", headers={"Origin": origin}),
        client.post(
            API + "/auth/web-login",
            headers={"Origin": origin},
            json={"username": "alice", "password": "example-password-123"},
        ),
    ):
        assert response.status_code == 403
        assert not any(name.lower().startswith("access-control") for name in response.headers)
    own = client.get(API + "/health", headers={"Origin": f"http://127.0.0.1:{port}"})
    assert own.status_code == 200
    assert not any(name.lower().startswith("access-control") for name in own.headers)


def test_foreign_host_header_gains_nothing_without_a_token(client):
    assert client.get(API + "/jobs", headers={"Host": "evil.example"}).status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/assets/../auth.py",
        "/assets/..%2fauth.py",
        "/assets/%2e%2e/auth.py",
        "/assets/..%5cauth.py",
        "/assets/%252e%252e/auth.py",
        "/assets/....//auth.py",
        "/assets/..%2f..%2fpyproject.toml",
        "/assets//../../auth.py",
        "/assets/%2e%2e%2f%2e%2e%2fjob_server/auth.py",
        "/..%2fjob_server/auth.py",
        "/assets/..%2f__init__.py",
    ],
)
def test_static_files_do_not_leave_the_web_root(client, path):
    response = client.get(path)
    assert response.status_code != 200
    assert b"scrypt" not in response.content and b"PLUGIN_VERSION" not in response.content


@pytest.mark.parametrize(
    "path",
    [
        "/assets/....//auth.py",
        "/assets/..../auth.py",
        "/assets/.../x",
        "/assets/...%20/x",
        "/assets/..%5c..%5cauth.py",
        "/assets/C:/Windows/win.ini",
        "/assets/app.js::$DATA",
        "/assets/APP~1.JS",
        "/assets/con",
        "/assets/nul",
        "/assets/app.js.",
        "/assets/app.js%00",
        "/assets/" + "." * 300,
        "/assets/" + "a/" * 400,
        "/assets/....//....//....//settings.json",
    ],
)
def test_odd_static_path_is_not_found_and_never_a_server_error(client, path):
    """Names of dots resolve oddly on Windows; the lookup once raised instead of refusing."""
    response = client.get(path)
    # Windows may open the page's own public script under another spelling; nothing else.
    public = client.get("/assets/app.js").content
    assert response.status_code in (400, 404) or response.content == public, response.status_code
    assert b"scrypt" not in response.content and b"data_dir" not in response.content


@pytest.mark.parametrize(
    "extra",
    [
        {"owner_id": "00000000-0000-0000-0000-000000000000"},
        {"priority": 1000},
        {"force_run": True},
        {"state": "DONE"},
        {"work_root": "C:/"},
        {"archive_path": "C:/"},
        {"held": False},
        {"role": "admin"},
        {"shell": "bash"},
        {"command": "who\x00ami"},
        {"command": "   "},
        {"resources": {"cpus_per_task": -1}},
        {"resources": {"cpus_per_task": True}},
        {"resources": {"cpus_per_task": 1, "nodes": 4}},
    ],
    ids=lambda extra: next(iter(extra)),
)
def test_job_cannot_set_privileged_or_unknown_fields(client, alice, extra):
    assert reserve(client, alice, **{"command": "whoami", **extra}).status_code == 400
    assert not client.app.state.db.rows("SELECT 1 FROM jobs")


UNSAFE_PATHS = [
    "../x",
    "a/../../x",
    "a\\b",
    "/abs",
    "C:/x",
    "a:b",
    "job.log",
    "JOB.LOG",
    "payload.ps1",
    "moleditpy_run.sh",
    ".moleditpy_rc",
    ".server_process",
    "CON",
    "nul.txt",
    "com1",
    "LPT1.txt",
    "a.",
    "a ",
    "a/./b",
    "a//b",
    "x\x00y",
    "a\nb",
    "x" * 300,
    "a*b",
    "a?b",
    'a"b',
    "a|b",
    "a<b",
]


@pytest.mark.parametrize("path", UNSAFE_PATHS, ids=[repr(path)[:24] for path in UNSAFE_PATHS])
def test_unsafe_manifest_path_is_rejected(client, alice, path):
    spec = [{"path": path, "size": 1, "sha256": hashlib.sha256(b"x").hexdigest()}]
    assert reserve(client, alice, files=spec).status_code == 400
    assert not client.app.state.db.rows("SELECT 1 FROM jobs")


@pytest.mark.parametrize("paths", [["a", "a/b"], ["A.txt", "a.txt"], ["d/x", "D/x"]])
def test_overlapping_manifest_paths_are_rejected(client, alice, paths):
    digest = hashlib.sha256(b"x").hexdigest()
    spec = [{"path": path, "size": 1, "sha256": digest} for path in paths]
    assert reserve(client, alice, files=spec).status_code == 400


MALFORMED = [
    ("GET", "/jobs?offset=-1", None),
    ("GET", "/jobs?limit=0", None),
    ("GET", "/jobs?limit=abc", None),
    ("GET", "/jobs?offset=99999999999999999999999", None),
    ("GET", "/jobs/%00", None),
    ("GET", "/jobs/'%20OR%201=1--", None),
    ("GET", "/browse?path=" + "a" * 3000, None),
    ("GET", "/browse?path='%20OR%201=1", None),
    ("GET", "/admin/events?after=-5", None),
    ("POST", "/jobs", b"null"),
    ("POST", "/jobs", b"[]"),
    ("POST", "/jobs", b"\xff\xfe{"),
    ("POST", "/jobs", b'{"command": "x", "files": "nope"}'),
    ("POST", "/jobs", b"[" * 100000),
    ("POST", "/auth/login", b"[" * 100000),
    ("POST", "/auth/token", b'{"device_id": 1, "nonce": [], "signature": {}}'),
]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    MALFORMED,
    ids=[f"{m} {p[:28]} {i}" for i, (m, p, _) in enumerate(MALFORMED)],
)
def test_malformed_input_is_a_client_error(client, alice, method, path, body):
    headers = {
        **alice["headers"],
        "Idempotency-Key": str(uuid.uuid4()),
        "Content-Type": "application/json",
    }
    response = client.request(method, API + path, headers=headers, content=body)
    assert 400 <= response.status_code < 500


@pytest.mark.parametrize("key", [None, "", "x' OR 1=1", "not-a-uuid", "0" * 200])
def test_job_needs_a_uuid_idempotency_key(client, alice, key):
    headers = dict(alice["headers"])
    if key is not None:
        headers["Idempotency-Key"] = key
    assert (
        client.post(API + "/jobs", headers=headers, json={"command": "whoami"}).status_code == 400
    )


TRAVERSAL = [
    "../../../secret.txt",
    "..%2f..%2f..%2fsecret.txt",
    "%2e%2e/%2e%2e/%2e%2e/secret.txt",
    "%2e%2e%2f%2e%2e%2f%2e%2e%2fsecret.txt",
    "..%5c..%5c..%5csecret.txt",
    "....//....//....//secret.txt",
    "%252e%252e/%252e%252e/%252e%252e/secret.txt",
    "sub/../../../../secret.txt",
    "sub%2f..%2f..%2f..%2f..%2fsecret.txt",
    "C%3A/Windows/win.ini",
    "%5c%5c%3f%5cC%3A%5cWindows%5cwin.ini",
    "out.txt%3A%3A$DATA",
    "out.txt.",
    "out.txt%20",
    "out.txt%00",
    "out.txt%00.png",
    "CON",
    "NUL",
    "nul.txt",
    "job.log",
    "JOB.LOG",
    ".moleditpy_rc",
    "payload.ps1",
    "PAYLOAD.PS1",
    "moleditpy_run.ps1",
    "moleditpy_run.sh",
    ".server_process",
    "sub",
    "%2e",
    "..%00",
]


@pytest.mark.parametrize("payload", TRAVERSAL)
def test_download_and_stat_stay_inside_the_job(client, alice, payload):
    job = committed_job(client, alice)
    assert (
        client.get(f"{API}/jobs/{job}/files/out.txt", headers=alice["headers"]).content == b"result"
    )
    download = client.get(f"{API}/jobs/{job}/files/{payload}", headers=alice["headers"])
    assert download.status_code in (400, 404) and MARKER not in download.content
    for raw in (True, False):
        # Once as the client wrote it, once as a correctly encoded parameter.
        stat = (
            client.get(
                f"{API}/browse/stat?path={job}/{payload}&digest=true", headers=alice["headers"]
            )
            if raw
            else client.get(
                f"{API}/browse/stat",
                params={"path": f"{job}/{payload}", "digest": "true"},
                headers=alice["headers"],
            )
        )
        assert MARKER not in stat.content
        assert stat.status_code in (400, 404) or (
            payload == "sub" and stat.json()["type"] == "directory"
        )
        listing = client.get(
            f"{API}/browse", params={"path": f"{job}/{payload}"}, headers=alice["headers"]
        )
        assert MARKER not in listing.content and b"secret.txt" not in listing.content


def short_name(path):
    """The 8.3 alias Windows gave this file, or None where the volume gives none."""
    if os.name != "nt":
        return None
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer)):
        return None
    alias = os.path.basename(buffer.value)
    return alias if alias.casefold() != path.name.casefold() else None


# The job's log and script are readable on purpose (files.READABLE); these two
# stay private under every name, the 8.3 alias included.
@pytest.mark.parametrize("reserved", [".moleditpy_rc", ".server_process"])
def test_reserved_file_is_not_served_under_its_short_name(client, alice, reserved):
    job = committed_job(client, alice)
    work = client.app.state.jobs.directory(job)
    (work / reserved).write_bytes(MARKER)
    alias = short_name(work / reserved)
    if alias is None:
        pytest.skip("This volume gives files no 8.3 short name")
    assert (work / alias).read_bytes() == MARKER  # the alias really opens the reserved file
    download = client.get(f"{API}/jobs/{job}/files/{alias}", headers=alice["headers"])
    assert download.status_code == 400 and MARKER not in download.content
    stat = client.get(
        f"{API}/browse/stat",
        params={"path": f"{job}/{alias}", "digest": "true"},
        headers=alice["headers"],
    )
    assert stat.status_code == 400
    # An ordinary file stays reachable under its own alias and its own name.
    (work / "a long result name.txt").write_bytes(b"result")
    ordinary = short_name(work / "a long result name.txt")
    for name in filter(None, ("a long result name.txt", ordinary)):
        assert (
            client.get(f"{API}/jobs/{job}/files/{name}", headers=alice["headers"]).content
            == b"result"
        )


def test_reserved_name_is_judged_by_the_resolved_path(tmp_path, monkeypatch):
    """The same refusal on a volume without short names: the alias is simulated."""
    from job_server import files
    from job_server.errors import ServerError

    (tmp_path / "moleditpy_run.ps1").write_bytes(MARKER)
    real = files.Path.resolve

    def resolve(self, *args, **kwargs):
        if self.name == "MOLEDI~1.PS1":
            self = self.with_name("moleditpy_run.ps1")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(files.Path, "resolve", resolve)
    with pytest.raises(ServerError) as refused:
        files.contained(tmp_path, "MOLEDI~1.PS1")
    assert refused.value.status == 400
    assert files.contained(tmp_path, "out.txt") == tmp_path / "out.txt"


@pytest.mark.parametrize(
    "form", ["..%2f..%2fcontrol", "%2e%2e", "{job}%2f..", "{JOB}", "{{{job}}}", "{hex}"]
)
def test_job_id_must_be_the_exact_identifier(client, alice, form):
    job = committed_job(client, alice)
    identifier = form.format(job=job, JOB=job.upper(), hex=job.replace("-", ""))
    for route in (
        f"/jobs/{identifier}/files/out.txt",
        f"/jobs/{identifier}/log",
        f"/jobs/{identifier}/archive",
    ):
        assert client.get(API + route, headers=alice["headers"]).status_code in (400, 404)


@pytest.mark.parametrize(
    "value",
    [
        "bytes=abc",
        "bytes=5-1",
        "bytes=0-0,2-3",
        "bytes=-5",
        "items=0-1",
        "bytes=99999999999999999999-",
    ],
)
def test_malformed_range_is_rejected(client, alice, value):
    job = committed_job(client, alice)
    response = client.get(
        f"{API}/jobs/{job}/files/out.txt", headers={**alice["headers"], "Range": value}
    )
    assert response.status_code == 416


def test_links_planted_inside_a_job_are_not_served(client, alice, tmp_path_factory):
    """A job runs as the server account and can plant links to anything it can read."""
    job = committed_job(client, alice)
    work = client.app.state.jobs.directory(job)
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.txt").write_bytes(MARKER)
    planted = []
    try:
        os.link(outside / "secret.txt", work / "hard.txt")
        planted.append("hard.txt")
    except OSError:
        pass
    try:
        (work / "sym.txt").symlink_to(outside / "secret.txt")
        (work / "symdir").symlink_to(outside, target_is_directory=True)
        planted += ["sym.txt", "symdir/secret.txt"]
    except OSError:
        pass
    if os.name == "nt":
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(work / "junction"), str(outside)],
            capture_output=True,
            check=False,
        )
        if created.returncode == 0:
            planted.append("junction/secret.txt")
    if not planted:
        pytest.skip("This account cannot create hard links, symlinks or junctions here")
    for path in planted:
        response = client.get(f"{API}/jobs/{job}/files/{path}", headers=alice["headers"])
        assert response.status_code in (400, 404) and MARKER not in response.content, path
        stat = client.get(
            f"{API}/browse/stat",
            params={"path": f"{job}/{path}", "digest": "true"},
            headers=alice["headers"],
        )
        assert stat.status_code in (400, 404), path
    roots = {path.split("/")[0] for path in planted}
    manifest = client.get(f"{API}/jobs/{job}/files", headers=alice["headers"]).json()
    assert not roots & {entry["path"].split("/")[0] for entry in manifest}
    listing = client.get(f"{API}/browse", params={"path": job}, headers=alice["headers"]).json()
    assert not roots & {entry["name"] for entry in listing["entries"]}
    archive = client.get(f"{API}/jobs/{job}/archive", headers=alice["headers"])
    assert archive.status_code == 200 and MARKER not in archive.content
    names = zipfile.ZipFile(io.BytesIO(archive.content)).namelist()
    assert "out.txt" in names and not any("secret" in name for name in names)
    for root in roots - {"hard.txt", "sym.txt"}:
        linked = client.get(
            f"{API}/jobs/{job}/archive", params={"path": root}, headers=alice["headers"]
        )
        assert linked.status_code in (400, 404) and MARKER not in linked.content


def test_upload_is_bound_to_owner_manifest_and_state(client, alice):
    bob = enroll(client, "bob")
    digest = hashlib.sha256(b"hello").hexdigest()
    job = reserve(client, alice, files=[{"path": "in.txt", "size": 5, "sha256": digest}]).json()[
        "id"
    ]
    put = lambda who, path, data, total: client.put(  # noqa: E731
        f"{API}/jobs/{job}/files/{path}",
        content=data,
        headers={**who["headers"], "Content-Range": f"bytes 0-{len(data) - 1}/{total}"},
    )
    assert put(alice, "other.txt", b"x", 1).status_code == 404
    assert put(alice, "..%2f..%2fserver.db", b"x", 1).status_code in (400, 404)
    assert put(bob, "in.txt", b"hello", 5).status_code == 404
    assert put(alice, "in.txt", b"x" * 50, 50).status_code == 400
    assert client.post(f"{API}/jobs/{job}/commit", headers=bob["headers"]).status_code == 404
    assert client.post(f"{API}/jobs/{job}/commit", headers=alice["headers"]).status_code == 409
    assert (
        client.get(f"{API}/browse", params={"path": job}, headers=alice["headers"]).status_code
        == 409
    )
    assert put(alice, "in.txt", b"hello", 5).status_code == 200
    assert client.post(f"{API}/jobs/{job}/commit", headers=alice["headers"]).status_code == 200
    assert put(alice, "in.txt", b"hello", 5).status_code == 409


OTHER_USER = [
    ("GET", "/jobs/{job}"),
    ("GET", "/jobs/{job}/log"),
    ("GET", "/jobs/{job}/files"),
    ("GET", "/jobs/{job}/files/out.txt"),
    ("GET", "/jobs/{job}/archive"),
    ("GET", "/jobs/{job}/uploads"),
    ("POST", "/jobs/{job}/cancel"),
    ("POST", "/jobs/{job}/commit"),
    ("GET", "/browse?path={job}"),
    ("GET", "/browse/stat?path={job}/out.txt"),
    ("GET", "/browse?path={job}/sub"),
]


@pytest.mark.parametrize(("method", "path"), OTHER_USER, ids=[f"{m} {p}" for m, p in OTHER_USER])
def test_another_users_job_is_invisible(client, alice, method, path):
    bob = enroll(client, "bob")
    job = committed_job(client, alice)
    response = call(
        client, method, path.format(job=job), bob["headers"], {} if method == "POST" else None
    )
    assert response.status_code == 404 and b"result" not in response.content
    assert (
        client.app.state.db.one("SELECT state FROM jobs WHERE id=?", (job,))["state"] == "PENDING"
    )


def test_another_users_job_cannot_be_listed_chained_or_its_device_revoked(client, alice):
    bob = enroll(client, "bob")
    job = committed_job(client, alice)
    assert job not in client.get(API + "/jobs", headers=bob["headers"]).text
    assert job not in client.get(API + "/browse", headers=bob["headers"]).text
    assert reserve(client, bob, after_job=job).status_code == 404
    revoke = client.post(f"{API}/me/devices/{alice['device_id']}/revoke", headers=bob["headers"])
    assert revoke.status_code == 404
    assert (
        client.get(f"{API}/jobs/{job}/files/out.txt", headers=alice["headers"]).status_code == 200
    )


ADMIN_ONLY = [
    ("GET", "/admin/users", None),
    ("GET", "/admin/jobs", None),
    ("GET", "/admin/events", None),
    ("GET", "/admin/devices", None),
    ("POST", "/admin/users", {"username": "evil", "password": "evil-password", "role": "admin"}),
    ("POST", "/admin/users/{self}/role", {"role": "admin"}),
    ("POST", "/admin/users/{admin}/password", {"new_password": "pwned-password"}),
    ("POST", "/admin/users/{admin}/disable", {}),
    ("POST", "/admin/users/{self}/enable", {}),
    ("DELETE", "/admin/users/{admin}", None),
    ("POST", "/admin/queue/pause", {"paused": True}),
    ("POST", "/admin/jobs/{job}/priority", {"priority": 5}),
    ("POST", "/admin/jobs/{job}/force-run", {"force_run": True}),
    ("POST", "/admin/jobs/{job}/owner", {"user_id": "{self}"}),
    ("POST", "/admin/jobs/{job}/mark-lost", {}),
    ("POST", "/admin/jobs/{job}/resources", {"cpus_per_task": 0, "memory_mb": 0}),
    ("POST", "/admin/jobs/move-finished", {}),
    ("POST", "/admin/users/{admin}/enable", {}),
    ("POST", "/admin/devices/{device}/revoke", {}),
    ("POST", "/admin/shutdown", {}),
]


@pytest.mark.parametrize(
    ("method", "path", "body"), ADMIN_ONLY, ids=[f"{m} {p}" for m, p, _ in ADMIN_ONLY]
)
def test_ordinary_user_cannot_reach_administration(client, method, path, body):
    admin = enroll(client, "admin", "admin")
    bob = enroll(client, "bob")
    job = committed_job(client, bob)
    path = path.format(
        self=bob["user"]["id"], admin=admin["user"]["id"], job=job, device=admin["device_id"]
    )
    assert call(client, method, path, bob["headers"], body).status_code == 403
    db = client.app.state.db
    assert db.one("SELECT role FROM users WHERE id=?", (bob["user"]["id"],))["role"] == "user"
    assert db.one("SELECT count(*) AS n FROM users")["n"] == 2
    assert db.metadata("paused") == "false"
    assert client.get(API + "/admin/users", headers=admin["headers"]).status_code == 200


def test_administrator_cannot_lock_itself_out_or_skip_its_own_password(client):
    admin = enroll(client, "admin", "admin")
    own = admin["user"]["id"]
    for method, path, body in (
        ("POST", f"/admin/users/{own}/disable", {}),
        ("POST", f"/admin/users/{own}/role", {"role": "user"}),
        ("DELETE", f"/admin/users/{own}", None),
        ("POST", f"/admin/users/{own}/password", {"new_password": "another-password"}),
    ):
        assert call(client, method, path, admin["headers"], body).status_code == 409
    assert client.get(API + "/admin/users", headers=admin["headers"]).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {"username": "weak", "password": "abc"},
        {"username": "../x", "password": "long-enough-password"},
        {"username": "a b", "password": "long-enough-password"},
        {"username": "x" * 65, "password": "long-enough-password"},
        {"username": "ok", "password": "long-enough-password", "role": "deleted"},
        {"username": "ok", "password": "long-enough-password", "role": "root"},
        {"username": "ok", "password": "long-enough-password", "enabled": False},
    ],
)
def test_administrator_cannot_create_a_malformed_account(client, body):
    admin = enroll(client, "admin", "admin")
    assert client.post(API + "/admin/users", headers=admin["headers"], json=body).status_code == 400
    assert client.app.state.db.one("SELECT count(*) AS n FROM users")["n"] == 1


def test_sessions_end_with_disable_and_device_revocation(client):
    admin = enroll(client, "admin", "admin")
    bob = enroll(client, "bob")
    user = bob["user"]["id"]
    challenge = {"device_id": bob["device_id"]}
    assert (
        client.post(f"{API}/admin/users/{user}/disable", headers=admin["headers"]).status_code
        == 200
    )
    assert client.get(API + "/me", headers=bob["headers"]).status_code == 401
    assert client.post(API + "/auth/challenge", json=challenge).status_code == 401
    assert (
        client.post(f"{API}/admin/users/{user}/enable", headers=admin["headers"]).status_code == 200
    )
    # Enabling the account again does not bring the old token back.
    assert client.get(API + "/me", headers=bob["headers"]).status_code == 401
    assert client.post(API + "/auth/challenge", json=challenge).status_code == 200
    revoked = client.post(
        f"{API}/admin/devices/{bob['device_id']}/revoke", headers=admin["headers"]
    )
    assert revoked.status_code == 200
    assert client.post(API + "/auth/challenge", json=challenge).status_code == 401


def test_stale_session_cannot_administer_or_enroll(client):
    admin = enroll(client, "admin", "admin")
    with client.app.state.db.transaction() as connection:
        connection.execute("UPDATE sessions SET authenticated_at=?", (time.time() - 400,))
    stale = client.get(API + "/admin/users", headers=admin["headers"])
    assert stale.status_code == 401 and stale.json()["code"] == "reauthenticate"
    created = client.post(
        API + "/admin/users",
        headers=admin["headers"],
        json={"username": "late", "password": "late-password"},
    )
    assert created.status_code == 401
    device = {"device_id": str(uuid.uuid4()), "public_key": KEY}
    assert (
        client.post(API + "/me/devices", headers=admin["headers"], json=device).status_code == 401
    )
    # Ordinary access continues until the token itself expires.
    assert client.get(API + "/me", headers=admin["headers"]).status_code == 200


def sign(key, challenge, device):
    message = signing_message(challenge["server_id"], device, challenge["nonce"])
    return base64.b64encode(key.sign(message)).decode()


def test_challenge_cannot_be_replayed_forged_or_moved_to_another_device(client, alice):
    bob = enroll(client, "bob")
    device = alice["device_id"]
    request = lambda: client.post(API + "/auth/challenge", json={"device_id": device}).json()  # noqa: E731
    token = lambda who, nonce, signature: (  # noqa: E731
        client.post(  # noqa: E731
            API + "/auth/token", json={"device_id": who, "nonce": nonce, "signature": signature}
        ).status_code
    )

    challenge = request()
    good = sign(alice["key"], challenge, device)
    assert token(device, challenge["nonce"], good) == 200
    assert token(device, challenge["nonce"], good) == 401

    challenge = request()
    forged = sign(Ed25519PrivateKey.generate(), challenge, device)
    assert token(device, challenge["nonce"], forged) == 401
    # The failed attempt consumed the nonce, so the real key cannot use it either.
    assert token(device, challenge["nonce"], sign(alice["key"], challenge, device)) == 401

    challenge = request()
    other = bob["device_id"]
    assert token(other, challenge["nonce"], sign(bob["key"], challenge, other)) == 401
    assert token(device, challenge["nonce"], "not base64 !!") == 401
    assert (
        client.post(API + "/auth/challenge", json={"device_id": str(uuid.uuid4())}).status_code
        == 401
    )


def test_enrolled_device_key_cannot_be_replaced(client, alice):
    session = client.post(
        API + "/auth/login", json={"username": "alice", "password": "example-password-123"}
    ).json()
    response = client.post(
        API + "/auth/devices",
        headers={"Authorization": "Bearer " + session["token"]},
        json={"device_id": alice["device_id"], "public_key": KEY},
    )
    assert response.status_code == 409
    assert client.get(API + "/me", headers=alice["headers"]).status_code == 200


def test_login_failure_reveals_nothing_and_echoes_nothing(client, alice):
    secret = "S3cretMarker-do-not-echo"
    wrong = client.post(API + "/auth/login", json={"username": "alice", "password": secret})
    unknown = client.post(API + "/auth/login", json={"username": "nobody-here", "password": secret})
    injected = client.post(
        API + "/auth/login", json={"username": "alice' OR '1'='1", "password": "' OR ''='"}
    )
    invalid = client.post(
        API + "/auth/login", json={"username": "alice", "password": secret, "extra": secret}
    )
    assert wrong.status_code == unknown.status_code == injected.status_code == 401
    assert wrong.json()["message"] == unknown.json()["message"] == injected.json()["message"]
    assert invalid.status_code == 400
    assert not any(secret in response.text for response in (wrong, unknown, invalid))


def test_password_guessing_is_capped_and_forwarded_headers_do_not_reset_it(client, alice):
    client.app.state.auth.attempts.clear()
    guess = lambda headers=None: (  # noqa: E731
        client.post(  # noqa: E731
            API + "/auth/login",
            headers=headers,
            json={"username": "alice", "password": "a-wrong-guess"},
        ).status_code
    )
    assert [guess() for _ in range(20)] == [401] * 20
    assert guess() == 429
    spoofed = {
        "X-Forwarded-For": "203.0.113.9",
        "X-Real-IP": "203.0.113.9",
        "Forwarded": "for=203.0.113.9",
    }
    assert guess(spoofed) == 429
    body = {"username": "alice", "password": "example-password-123"}
    assert client.post(API + "/auth/web-login", json=body).status_code == 429
    assert (
        client.post(API + "/auth/challenge", json={"device_id": alice["device_id"]}).status_code
        == 429
    )
    # The limit covers sign-in only; a signed-in user keeps working.
    assert client.get(API + "/jobs", headers=alice["headers"]).status_code == 200


QUEUE_NEIGHBOUR = [
    ("GET", "/jobs/{job}"),
    ("GET", "/jobs/{job}/log"),
    ("GET", "/jobs/{job}/files"),
    ("GET", "/jobs/{job}/archive"),
    ("GET", "/jobs/{job}/uploads"),
    ("POST", "/jobs/{job}/cancel"),
    ("POST", "/jobs/{job}/note"),
    ("GET", "/browse?path={job}"),
    ("POST", "/admin/jobs/{job}/priority"),
    ("POST", "/admin/jobs/{job}/force-run"),
    ("POST", "/admin/jobs/{job}/owner"),
]
HOSTILE_NAME = "<img src=x onerror=alert(1)>"


def waiting_neighbours(client, alice):
    bob = enroll(client, "bob")
    mine = pending(client, alice, name="alice waiting", command="secret-program --alice")
    theirs = pending(client, bob, name=HOSTILE_NAME, command="secret-program --bob")
    return bob, mine, theirs


def test_shared_queue_gives_a_neighbour_nothing_to_act_on(client, alice):
    """The queue shows that a neighbour's job waits, and no handle on the job itself."""
    _, mine, theirs = waiting_neighbours(client, alice)
    response = client.get(API + "/queue", headers=alice["headers"])
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert theirs not in response.text and "secret-program" not in response.text
    own, other = response.json()["waiting"]
    assert own["job_id"] == mine and other["job_id"] is None
    assert other["name"] == HOSTILE_NAME  # carried as data; the page writes it as text
    allowed = {
        "job_id",
        "name",
        "note",
        "owner",
        "mine",
        "cpus",
        "memory_mb",
        "gpus",
        "priority",
        "position",
        "display_state",
        "force_run",
    }
    assert set(own) == allowed and set(other) == allowed
    detail = client.get(f"{API}/jobs/{mine}", headers=alice["headers"]).json()
    assert detail["queue_ahead"] == 0 and "username" not in detail


@pytest.mark.parametrize(
    ("method", "path"), QUEUE_NEIGHBOUR, ids=[f"{m} {p}" for m, p in QUEUE_NEIGHBOUR]
)
def test_job_seen_in_the_queue_is_still_out_of_reach(client, alice, method, path):
    bob, _, theirs = waiting_neighbours(client, alice)
    body = None
    if method == "POST":
        body = (
            {"user_id": alice["user"]["id"]}
            if path.endswith("/owner")
            else {"note": "alice was here"}
            if path.endswith("/note")
            else {"priority": 9, "force_run": True}
        )
    response = call(client, method, path.format(job=theirs), alice["headers"], body)
    assert response.status_code == (403 if "/admin/" in path else 404)
    row = client.app.state.db.one(
        "SELECT state,priority,force_run,owner_id FROM jobs WHERE id=?", (theirs,)
    )
    assert (row["state"], row["priority"], row["force_run"]) == ("PENDING", 0, 0)
    assert row["owner_id"] == bob["user"]["id"]
    spec = client.app.state.db.one("SELECT spec FROM jobs WHERE id=?", (theirs,))["spec"]
    assert "alice was here" not in spec


@pytest.mark.parametrize(
    "query",
    [
        "?limit=-1",
        "?offset=99999999999999999999",
        "?all=true&admin=1",
        "?job_id={job}",
        "?owner=bob'%20OR%201=1--",
        "?role=admin",
        "?" + "a=b&" * 2000,
    ],
)
def test_queue_query_parameters_reveal_nothing_more(client, alice, query):
    _, _, theirs = waiting_neighbours(client, alice)
    response = client.get(API + "/queue" + query.format(job=theirs), headers=alice["headers"])
    assert response.status_code in (200, 400) and theirs not in response.text
    if response.status_code == 200:
        assert [entry["job_id"] for entry in response.json()["waiting"] if not entry["mine"]] == [
            None
        ]


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_queue_is_read_only(client, alice, method):
    headers = {**alice["headers"], "Idempotency-Key": str(uuid.uuid4())}
    assert (
        call(client, method, "/queue", headers, None if method == "DELETE" else {}).status_code
        == 405
    )


def test_queue_refuses_enrollment_and_ended_sessions(client, alice):
    bob, _, theirs = waiting_neighbours(client, alice)
    admin = enroll(client, "root", "admin")
    assert client.get(API + "/queue", headers=bob["enrollment"]).status_code == 401
    assert (
        client.get(
            API + "/queue", headers={"Authorization": alice["headers"]["Authorization"][:-2]}
        ).status_code
        == 401
    )
    disabled = client.post(
        f"{API}/admin/users/{bob['user']['id']}/disable", headers=admin["headers"]
    )
    assert disabled.status_code == 200, disabled.text
    assert client.get(API + "/queue", headers=bob["headers"]).status_code == 401
    # The disabled user's job is still in line, and still without its ID for a neighbour.
    listed = client.get(API + "/queue", headers=alice["headers"])
    assert theirs not in listed.text and len(listed.json()["waiting"]) == 2
    assert (
        client.post(
            f"{API}/admin/users/{bob['user']['id']}/enable", headers=admin["headers"]
        ).status_code
        == 200
    )
    assert client.get(API + "/queue", headers=bob["headers"]).status_code == 401


@pytest.mark.parametrize(
    "guess",
    [
        "MOLEDI~1.PS1",
        "MOLEDI~2.PS1",
        "moledi~1.ps1",
        "MOLEDI~1.SH",
        "MOLEDI~1",
        "SERVER~1",
        "PAYLOA~1.PS1",
        "JOB~1.LOG",
    ],
)
def test_guessed_short_name_serves_no_reserved_file(client, alice, guess):
    """As an attacker would try it: guessing the alias, with every reserved file present."""
    job = committed_job(client, alice)
    work = client.app.state.jobs.directory(job)
    # The private ones hold the secret; the readable log and script hold
    # something harmless, so an alias that reaches them proves nothing leaked.
    for name in (".moleditpy_rc", ".server_process"):
        (work / name).write_bytes(MARKER)
    for name in ("moleditpy_run.ps1", "moleditpy_run.sh", "payload.ps1", "job.log"):
        (work / name).write_bytes(b"readable")
    for who in (alice, enroll(client, "root", "admin")):
        download = client.get(f"{API}/jobs/{job}/files/{guess}", headers=who["headers"])
        assert MARKER not in download.content
        stat = client.get(
            f"{API}/browse/stat",
            params={"path": f"{job}/{guess}", "digest": "true"},
            headers=who["headers"],
        )
        assert stat.status_code in (200, 400, 404)
        if stat.status_code == 200:
            assert stat.json()["sha256"] != hashlib.sha256(MARKER).hexdigest()
    archive = client.get(f"{API}/jobs/{job}/archive", headers=alice["headers"])
    assert archive.status_code == 200 and MARKER not in archive.content
    listing = client.get(f"{API}/browse", params={"path": job}, headers=alice["headers"]).json()
    assert {entry["name"] for entry in listing["entries"]} == {
        "in.txt",
        "out.txt",
        "sub",
        "moleditpy_run.ps1",
        "moleditpy_run.sh",
        "payload.ps1",
        "job.log",
    }


# Sweeps added by the penetration test of 0.13.2.


def test_hold_is_refused_to_a_stranger_and_outside_the_waiting_state(client, alice):
    bob = enroll(client, "bob")
    job = pending(client, alice)
    hold = lambda who, target=job, body={"held": True}: (  # noqa: E731
        client.post(  # noqa: E731
            f"{API}/jobs/{target}/hold", headers=who, json=body
        ).status_code
    )
    assert hold(bob["headers"]) == 404
    assert hold(alice["enrollment"]) == 401
    assert hold(alice["headers"], NOBODY) == 404
    for body in (
        {"held": "yes"},
        {"held": 1},
        {"held": None},
        {},
        {"held": True, "force_run": True},
    ):
        assert hold(alice["headers"], body=body) == 400
    assert client.app.state.db.one("SELECT held,force_run FROM jobs WHERE id=?", (job,)) == {
        "held": 0,
        "force_run": 0,
    }
    with client.app.state.db.transaction() as connection:
        connection.execute("UPDATE jobs SET state='DONE' WHERE id=?", (job,))
    assert hold(alice["headers"]) == 409
    uploading = reserve(client, alice).json()["id"]
    assert hold(alice["headers"], uploading) == 409


@pytest.mark.parametrize(
    "query",
    [
        "since=-1",
        "since=1e12",
        "since=nan",
        "since=inf",
        "since=abc",
        "since=1;DROP TABLE jobs",
        "since=" + "9" * 400,
    ],
)
def test_history_query_is_strict(client, alice, query):
    response = client.get(f"{API}/system/resources/history?{query}", headers=alice["headers"])
    assert response.status_code == 400


def test_history_and_resources_name_no_job_or_user(client, alice):
    bob = enroll(client, "bob")
    job = pending(client, alice, name="alice-secret-name", command="secret-program --alice")
    client.app.state.scheduler.history.sample()
    history = client.get(
        f"{API}/system/resources/history?since=0&owner=alice&job_id={job}&limit=999999",
        headers=bob["headers"],
    )
    assert history.status_code == 200
    assert set(history.json()) == {
        "interval",
        "keep_seconds",
        "fields",
        "now",
        "resolution",
        "samples",
    }
    assert history.json()["samples"] and all(
        len(row) == len(history.json()["fields"]) for row in history.json()["samples"]
    )
    resources = client.get(API + "/system/resources", headers=bob["headers"])
    for response in (history, resources):
        assert not any(text in response.text for text in (job, "alice", "secret-program"))
    assert (
        client.get(API + "/system/resources/history", headers=bob["enrollment"]).status_code == 401
    )


def test_deleted_account_cannot_sign_in_or_be_revived(client):
    admin = enroll(client, "admin", "admin")
    bob = enroll(client, "bob")
    user = bob["user"]["id"]
    deleted = client.delete(f"{API}/admin/users/{user}", headers=admin["headers"])
    assert deleted.status_code == 200
    assert client.get(API + "/me", headers=bob["headers"]).status_code == 401
    assert (
        client.post(API + "/auth/challenge", json={"device_id": bob["device_id"]}).status_code
        == 401
    )
    for username, password in (
        ("bob", "example-password-123"),
        ("deleted-" + user, ""),
        ("deleted-" + user, "example-password-123"),
    ):
        for route in ("/auth/login", "/auth/web-login"):
            response = client.post(API + route, json={"username": username, "password": password})
            assert response.status_code == 401
    for method, path, body in (
        ("POST", f"/admin/users/{user}/enable", {}),
        ("POST", f"/admin/users/{user}/role", {"role": "admin"}),
        ("POST", f"/admin/users/{user}/password", {"new_password": "back-again-123"}),
        ("DELETE", f"/admin/users/{user}", None),
    ):
        assert call(client, method, path, admin["headers"], body).status_code == 404
    row = client.app.state.db.one(
        "SELECT role,enabled,password_hash FROM users WHERE id=?", (user,)
    )
    assert row == {"role": "deleted", "enabled": 0, "password_hash": ""}


def test_password_change_needs_the_old_password_and_cannot_be_aimed(client, alice):
    bob = enroll(client, "bob")
    before = client.app.state.db.rows("SELECT id,password_hash FROM users ORDER BY id")
    change = lambda body: client.post(API + "/me/password", headers=alice["headers"], json=body)  # noqa: E731
    assert (
        change(
            {"current_password": "a-wrong-guess", "new_password": "new-password-123"}
        ).status_code
        == 403
    )
    assert change({"new_password": "new-password-123"}).status_code == 400
    assert (
        change({"current_password": "example-password-123", "new_password": "abc"}).status_code
        == 400
    )
    aimed = {"current_password": "example-password-123", "new_password": "new-password-123"}
    for extra in ({"user_id": bob["user"]["id"]}, {"username": "bob"}, {"role": "admin"}):
        assert change({**aimed, **extra}).status_code == 400
    assert client.app.state.db.rows("SELECT id,password_hash FROM users ORDER BY id") == before
    # A mistyped password does not end the session that typed it.
    assert client.get(API + "/me", headers=alice["headers"]).status_code == 200


def test_activity_log_holds_no_password_or_token(client):
    admin = enroll(client, "admin", "admin")
    secret = "S3cretMarker-do-not-record"
    client.post(API + "/auth/login", json={"username": "admin", "password": secret})
    client.post(API + "/auth/web-login", json={"username": "admin", "password": secret})
    created = client.post(
        API + "/admin/users",
        headers=admin["headers"],
        json={"username": "carol", "password": secret},
    )
    assert created.status_code == 201
    session = client.post(
        API + "/auth/web-login", json={"username": "carol", "password": secret}
    ).json()
    carol = {"Authorization": "Bearer " + session["token"]}
    changed = client.post(
        API + "/me/password",
        headers=carol,
        json={"current_password": secret, "new_password": secret + "-2"},
    )
    assert changed.status_code == 200
    reset = client.post(
        f"{API}/admin/users/{created.json()['id']}/password",
        headers=admin["headers"],
        json={"new_password": secret + "-3"},
    )
    assert reset.status_code == 200
    events = client.get(API + "/admin/events?newest=1000", headers=admin["headers"])
    assert events.status_code == 200 and "password_changed" in events.text
    token = admin["headers"]["Authorization"].split()[1]
    assert not any(
        text in events.text for text in (secret, token, session["token"], "example-password-123")
    )


@pytest.mark.parametrize(
    "path",
    [
        "/tls/ca",
        "/tls/ca-key",
        "/tls/ca-key.bin",
        "/tls/server-key.pem",
        "/tls/server-key-password.bin",
        "/tls/ca/../ca-key.bin",
        "/tls/ca%2f..%2fca-key.bin",
        "/tls/",
    ],
)
def test_no_key_is_served_from_the_certificate_route(client, alice, path):
    root = client.app.state.settings.root
    (root / "tls").mkdir(exist_ok=True)
    for name in ("ca-key.bin", "server-key.pem", "server-key-password.bin"):
        (root / "tls" / name).write_bytes(MARKER)
    # Local HTTPS is off here, so even the public certificate is not offered.
    for headers in ({}, alice["headers"]):
        response = client.get(API + path, headers=headers)
        assert response.status_code in (400, 404) and MARKER not in response.content
    for method in ("POST", "PUT", "DELETE"):
        response = client.request(method, API + "/tls/ca", headers=alice["headers"], content=b"x")
        assert response.status_code == 405
