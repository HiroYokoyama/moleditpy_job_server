import hashlib
import os

from .conftest import reserve


def _finished_file(client, alice, content):
    job_id = reserve(client, alice).json()["id"]
    client.post(f"/api/v1/jobs/{job_id}/commit", headers=alice["headers"])
    path = client.app.state.jobs.directory(job_id) / "result.out"
    path.write_bytes(content)
    return f"/api/v1/jobs/{job_id}/files/result.out", path


def _growing(monkeypatch, path):
    """Append to ``path`` each time its descriptor is measured, as a running job would."""
    real = os.fstat
    inode = path.stat().st_ino

    def fstat(fd):
        info = real(fd)
        if info.st_ino == inode:
            with path.open("ab") as stream:
                stream.write(b"more output\n")
        return info

    monkeypatch.setattr(os, "fstat", fstat)


def test_a_growing_file_is_sent_with_the_digest_of_the_bytes_sent(client, alice, monkeypatch):
    route, path = _finished_file(client, alice, b"first output\n" * 100)
    _growing(monkeypatch, path)
    response = client.get(route, headers=alice["headers"])
    assert response.status_code == 200
    assert int(response.headers["Content-Length"]) == len(response.content)
    assert response.headers["X-SHA256"] == hashlib.sha256(response.content).hexdigest()


def test_a_resumed_growing_file_is_sent_with_the_digest_of_the_whole_snapshot(
    client, alice, monkeypatch
):
    route, path = _finished_file(client, alice, b"first output\n" * 100)
    head = path.read_bytes()[:500]
    _growing(monkeypatch, path)
    response = client.get(route, headers={**alice["headers"], "Range": "bytes=500-"})
    assert response.status_code == 206
    start, total = response.headers["Content-Range"].split(" ")[1].split("/")
    assert start.startswith("500-") and int(total) == 500 + len(response.content)
    assert response.headers["X-SHA256"] == hashlib.sha256(head + response.content).hexdigest()
