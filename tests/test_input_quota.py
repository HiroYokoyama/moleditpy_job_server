import hashlib

from .conftest import reserve


def _files(size):
    return [{"path": "input.inp", "size": size, "sha256": hashlib.sha256(b"x" * size).hexdigest()}]


def test_ended_jobs_do_not_count_toward_the_input_quota(client, alice):
    client.app.state.settings.storage_quota_mb = 1
    size = 600 * 1024
    first = reserve(client, alice, files=_files(size))
    assert first.status_code == 201, first.text
    assert reserve(client, alice, files=_files(size)).status_code == 413
    job_id = first.json()["id"]
    cancelled = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=alice["headers"])
    assert cancelled.json()["state"] == "CANCELLED"
    assert reserve(client, alice, files=_files(size)).status_code == 201


def test_running_jobs_still_count_toward_the_input_quota(client, alice):
    client.app.state.settings.storage_quota_mb = 1
    size = 600 * 1024
    job_id = reserve(client, alice, files=_files(size)).json()["id"]
    with client.app.state.db.transaction() as c:
        c.execute("UPDATE jobs SET state='RUNNING' WHERE id=?", (job_id,))
    assert reserve(client, alice, files=_files(size)).status_code == 413
