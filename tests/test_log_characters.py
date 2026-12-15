"""Log pieces split at a byte offset must join into the text that was written."""

import pytest

from .conftest import reserve


@pytest.fixture
def logged(client, alice):
    identifier = reserve(client, alice).json()["id"]
    client.post(f"/api/v1/jobs/{identifier}/commit", headers=alice["headers"])
    path = client.app.state.jobs.directory(identifier) / "job.log"

    def read(offset, limit):
        return client.get(
            f"/api/v1/jobs/{identifier}/log?offset={offset}&limit={limit}",
            headers=alice["headers"],
        ).json()

    return path, read


@pytest.mark.parametrize("limit", [100, 101, 102, 4, 5, 7])
def test_pieces_join_without_replacement_characters(logged, limit):
    path, read = logged
    text = "計算 ✓ résumé 😀 " * 20
    path.write_bytes(text.encode("utf-8"))
    joined, offset = "", 0
    while offset < path.stat().st_size:
        piece = read(offset, limit)
        assert piece["next_offset"] > offset
        joined += piece["text"]
        offset = piece["next_offset"]
    assert joined == text


def test_a_character_still_being_written_waits_for_its_end(logged):
    path, read = logged
    whole = "完了".encode("utf-8")
    path.write_bytes(whole[:4])
    first = read(0, 65536)
    assert first["text"] == "完" and first["next_offset"] == 3
    second = read(3, 65536)
    assert second["text"] == "" and second["next_offset"] == 3
    path.write_bytes(whole)
    assert read(3, 65536)["text"] == "了"


def test_a_short_read_inside_the_log_still_moves_on(logged):
    path, read = logged
    path.write_bytes("完了".encode("utf-8"))
    piece = read(0, 1)
    assert piece["next_offset"] == 1 and piece["size"] == 6
