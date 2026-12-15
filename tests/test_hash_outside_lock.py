import hashlib
import threading

from job_server import jobs as jobs_module

from .conftest import reserve


def _lock_free(db):
    """Whether another thread can take the database lock right now."""
    result = []

    def probe():
        taken = db.lock.acquire(timeout=2)
        if taken:
            db.lock.release()
        result.append(taken)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    return result[0]


def _job(client, alice, data):
    files = [{"path": "input.inp", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}]
    job_id = reserve(client, alice, files=files).json()["id"]
    return f"/api/v1/jobs/{job_id}", job_id


def test_upload_and_commit_hash_without_holding_the_database_lock(client, alice, monkeypatch):
    db = client.app.state.db
    seen = []
    real = jobs_module.sha256

    def watched(path, stop=None):
        seen.append(_lock_free(db))
        return real(path, stop)

    monkeypatch.setattr(jobs_module, "sha256", watched)
    data = b"example input data"
    base, _ = _job(client, alice, data)
    response = client.put(base + "/files/input.inp", content=data, headers=alice["headers"])
    assert response.json() == {"offset": len(data), "complete": True}
    assert client.post(base + "/commit", headers=alice["headers"]).json()["state"] == "PENDING"
    assert seen == [True, True]


def test_commit_refuses_an_input_that_changed_while_it_was_hashed(client, alice, monkeypatch):
    real = jobs_module.sha256
    data = b"example input data"
    base, job_id = _job(client, alice, data)
    client.put(base + "/files/input.inp", content=data, headers=alice["headers"])

    def rewritten(path, stop=None):
        digest = real(path, stop)
        path.write_bytes(b"other example input")
        return digest

    monkeypatch.setattr(jobs_module, "sha256", rewritten)
    assert client.post(base + "/commit", headers=alice["headers"]).status_code == 409
    job = client.get(base, headers=alice["headers"]).json()
    assert job["state"] == "UPLOADING"


def test_final_chunk_refuses_a_file_that_changed_while_it_was_hashed(client, alice, monkeypatch):
    real = jobs_module.sha256
    data = b"example input data"
    base, _ = _job(client, alice, data)

    def rewritten(path, stop=None):
        digest = real(path, stop)
        path.write_bytes(b"other example input")
        return digest

    monkeypatch.setattr(jobs_module, "sha256", rewritten)
    response = client.put(base + "/files/input.inp", content=data, headers=alice["headers"])
    assert response.status_code == 409
    assert client.get(base + "/uploads", headers=alice["headers"]).json()[0]["complete"] == 0
