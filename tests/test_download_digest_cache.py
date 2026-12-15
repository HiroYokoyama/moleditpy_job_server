import hashlib

import pytest

from job_server import files as files_module

from .conftest import reserve


@pytest.fixture
def hashed(monkeypatch):
    calls = []
    real = files_module.stream_sha256

    def counted(stream, size):
        calls.append(size)
        return real(stream, size)

    monkeypatch.setattr(files_module, "stream_sha256", counted)
    return calls


def _result(client, alice, content):
    job_id = reserve(client, alice).json()["id"]
    client.post(f"/api/v1/jobs/{job_id}/commit", headers=alice["headers"])
    path = client.app.state.jobs.directory(job_id) / "result.out"
    path.write_bytes(content)
    return f"/api/v1/jobs/{job_id}/files/result.out", path


def _resume(client, alice, route, start):
    return client.get(route, headers={**alice["headers"], "Range": f"bytes={start}-"})


def test_a_resume_of_a_settled_file_reuses_its_digest(client, alice, hashed, monkeypatch):
    monkeypatch.setattr(files_module.DigestCache, "SETTLED_NS", -1)
    content = b"result data\n" * 100
    route, _ = _result(client, alice, content)
    whole = client.get(route, headers=alice["headers"])
    resumed = _resume(client, alice, route, 600)
    assert hashed == [len(content)]
    assert whole.headers["X-SHA256"] == resumed.headers["X-SHA256"]
    assert resumed.headers["X-SHA256"] == hashlib.sha256(content).hexdigest()


def test_a_whole_download_always_hashes_afresh(client, alice, hashed, monkeypatch):
    monkeypatch.setattr(files_module.DigestCache, "SETTLED_NS", -1)
    route, _ = _result(client, alice, b"result data\n" * 100)
    for _ in range(2):
        client.get(route, headers=alice["headers"])
    assert len(hashed) == 2


def test_a_changed_file_is_hashed_again(client, alice, hashed, monkeypatch):
    monkeypatch.setattr(files_module.DigestCache, "SETTLED_NS", -1)
    content = b"result data\n" * 100
    route, path = _result(client, alice, content)
    _resume(client, alice, route, 600)
    with path.open("ab") as stream:
        stream.write(b"more\n")
    response = _resume(client, alice, route, 600)
    assert hashed == [len(content), len(content) + 5]
    assert response.headers["X-SHA256"] == hashlib.sha256(content + b"more\n").hexdigest()


def test_a_file_changed_just_now_is_not_kept(client, alice, hashed):
    route, _ = _result(client, alice, b"result data\n" * 100)
    for _ in range(2):
        _resume(client, alice, route, 600)
    assert len(hashed) == 2
