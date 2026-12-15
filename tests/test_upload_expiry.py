import hashlib
import os
import time

from job_server.maintenance import UPLOAD_EXPIRY

from .conftest import reserve

CONTENT = b"partial input"


def upload_job(client, identity):
    files = [
        {"path": "in.inp", "size": 2 * len(CONTENT), "sha256": hashlib.sha256(b"x").hexdigest()}
    ]
    job_id = reserve(client, identity, files=files).json()["id"]
    response = client.put(
        f"/api/v1/jobs/{job_id}/files/in.inp",
        content=CONTENT,
        headers={
            **identity["headers"],
            "Content-Range": f"bytes 0-{len(CONTENT) - 1}/{2 * len(CONTENT)}",
        },
    )
    assert response.status_code == 200, response.text
    return job_id


def staging(client, job_id):
    return client.app.state.jobs.directory(job_id, True).parent


def age(client, job_id, seconds, files=True):
    """Make the job and, unless files is False, its upload look seconds old."""
    then = time.time() - seconds
    with client.app.state.db.transaction() as c:
        c.execute("UPDATE jobs SET created_at=? WHERE id=?", (then, job_id))
    if files:
        for directory, _, names in os.walk(staging(client, job_id)):
            for path in [directory, *(os.path.join(directory, n) for n in names)]:
                os.utime(path, (then, then))


def upkeep(client):
    return client.app.state.scheduler.maintenance


def state(client, job_id):
    return client.app.state.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))


def test_an_abandoned_upload_is_cancelled_and_its_files_removed(client, alice):
    job_id = upload_job(client, alice)
    folder = staging(client, job_id)
    assert folder.is_dir()
    age(client, job_id, UPLOAD_EXPIRY + 60)
    upkeep(client).expire_uploads()
    job = state(client, job_id)
    assert job["state"] == "CANCELLED" and job["reason"] == "upload_expired"
    assert job["ended_at"]
    assert not folder.exists()
    events = client.app.state.db.rows(
        "SELECT event FROM events WHERE job_id=? AND event='job_upload_expired'", (job_id,)
    )
    assert len(events) == 1
    # It no longer counts toward the owner's queue, and a late chunk is refused.
    late = client.put(
        f"/api/v1/jobs/{job_id}/files/in.inp",
        content=CONTENT,
        headers={**alice["headers"], "Content-Range": "bytes 0-12/26"},
    )
    assert late.status_code == 409


def test_an_old_job_still_receiving_chunks_is_kept(client, alice):
    job_id = upload_job(client, alice)
    # Reserved long ago, but the last chunk arrived just now.
    age(client, job_id, UPLOAD_EXPIRY + 60, files=False)
    upkeep(client).expire_uploads()
    assert state(client, job_id)["state"] == "UPLOADING"
    assert staging(client, job_id).is_dir()


def test_a_recent_upload_is_kept(client, alice):
    job_id = upload_job(client, alice)
    age(client, job_id, UPLOAD_EXPIRY - 3600)
    upkeep(client).expire_uploads()
    assert state(client, job_id)["state"] == "UPLOADING"


def test_a_job_chained_after_an_abandoned_upload_is_blocked_not_waiting(client, alice):
    first = upload_job(client, alice)
    second = reserve(client, alice, after_job=first).json()["id"]
    client.post(f"/api/v1/jobs/{second}/commit", headers=alice["headers"])
    age(client, first, UPLOAD_EXPIRY + 60)
    upkeep(client).expire_uploads()
    shown = client.get(f"/api/v1/jobs/{second}", headers=alice["headers"]).json()
    assert shown["display_state"] == "BLOCKED"


def test_cancelling_during_upload_removes_the_staging_folder(client, alice):
    job_id = upload_job(client, alice)
    folder = staging(client, job_id)
    assert folder.is_dir()
    response = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=alice["headers"])
    assert response.json()["state"] == "CANCELLED"
    assert not folder.exists()
