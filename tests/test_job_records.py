"""The server's record of each job, written into the job's folder.

The database is the only place that knows who ran a job, under which account,
what its note said and who changed it. These tests hold the copy of that kept
beside the job's results: what it says, that it follows the job's activity,
that it survives the activity log being archived, and that an administrator
can have it written for every job, old ones included.
"""

import json

from job_server.files import READABLE, RESERVED
from job_server.records import FORMAT, RECORD_NAME, read_previous, write_all, write_stale

from .conftest import enroll, reserve
from .test_queue_controls import pending

API = "/api/v1"


def folder(client, job_id):
    return client.app.state.jobs.directory(job_id)


def record(client, job_id):
    return json.loads((folder(client, job_id) / RECORD_NAME).read_text("utf-8"))


def write(client):
    return write_stale(client.app.state.db, client.app.state.settings)


def test_a_job_gets_a_record_with_its_owner_note_and_server(client, alice):
    job_id = pending(client, alice, note="about 3 h")
    assert write(client) == 1
    data = record(client, job_id)
    assert data["format"] == FORMAT
    assert data["server_id"] == client.app.state.db.metadata("server_id")
    assert data["job"]["id"] == job_id
    assert data["job"]["name"] == "example"
    assert data["job"]["note"] == "about 3 h"
    assert data["job"]["owner"] == "alice"
    assert data["job"]["command"] == "echo hello"
    assert data["execution"]["work_dir"] == str(folder(client, job_id))
    assert data["execution"]["run_as"] and data["execution"]["run_on"]
    assert [entry["event"] for entry in data["history"]][:2] == ["job_created", "job_committed"]


def test_every_note_it_has_had_is_kept_in_order(client, alice):
    job_id = pending(client, alice, note="first")
    for note in ("second", ""):
        response = client.post(
            f"{API}/jobs/{job_id}/note", json={"note": note}, headers=alice["headers"]
        )
        assert response.status_code == 200, response.text
    write(client)
    notes = record(client, job_id)["note_history"]
    assert [entry["note"] for entry in notes] == ["first", "second", ""]
    assert notes[1]["by"] == "alice"


def test_it_is_rewritten_only_after_new_activity(client, alice):
    job_id = pending(client, alice)
    assert write(client) == 1
    assert write(client) == 0
    client.post(f"{API}/jobs/{job_id}/note", json={"note": "later"}, headers=alice["headers"])
    assert write(client) == 1
    assert record(client, job_id)["job"]["note"] == "later"


def test_history_survives_the_activity_log_being_archived(client, alice):
    job_id = pending(client, alice, note="kept")
    write(client)
    with client.app.state.db.transaction() as connection:
        connection.execute("DELETE FROM events WHERE job_id=?", (job_id,))
        connection.execute("UPDATE jobs SET record_seq=0 WHERE id=?", (job_id,))
    write(client)
    events = [entry["event"] for entry in record(client, job_id)["history"]]
    assert "job_created" in events


def test_an_activity_row_written_twice_counts_once(client, alice):
    job_id = pending(client, alice)
    write(client)
    path = folder(client, job_id) / RECORD_NAME
    data = json.loads(path.read_text("utf-8"))
    for entry in data["history"]:
        entry["by"] = "a deleted user's id"
    path.write_text(json.dumps(data), "utf-8")
    with client.app.state.db.transaction() as connection:
        connection.execute("UPDATE jobs SET record_seq=0 WHERE id=?", (job_id,))
    write(client)
    seqs = [entry["seq"] for entry in record(client, job_id)["history"]]
    assert len(seqs) == len(set(seqs))


def test_a_job_still_uploading_has_no_folder_and_is_skipped(client, alice):
    response = reserve(client, alice)
    assert response.status_code == 201
    assert write(client) == 0


def test_a_damaged_record_is_replaced_not_fatal(client, alice):
    job_id = pending(client, alice)
    (folder(client, job_id) / RECORD_NAME).write_text("{ not json", "utf-8")
    assert read_previous(folder(client, job_id) / RECORD_NAME) is None
    with client.app.state.db.transaction() as connection:
        connection.execute("UPDATE jobs SET record_seq=0 WHERE id=?", (job_id,))
    assert write(client) == 1
    assert record(client, job_id)["job"]["id"] == job_id


def test_a_client_cannot_upload_over_it_but_can_download_it(client, alice):
    assert RECORD_NAME in RESERVED and RECORD_NAME in READABLE
    files = [{"path": RECORD_NAME, "size": 2, "sha256": "0" * 64}]
    assert reserve(client, alice, files=files).status_code == 400
    job_id = pending(client, alice)
    write(client)
    response = client.get(f"{API}/jobs/{job_id}/files/{RECORD_NAME}", headers=alice["headers"])
    assert response.status_code == 200, response.text
    assert json.loads(response.content)["job"]["id"] == job_id


def test_job_managers_own_record_is_an_ordinary_upload(client, alice):
    # Job Manager uploads .moleditpy_job.json with the inputs.
    files = [{"path": ".moleditpy_job.json", "size": 2, "sha256": "0" * 64}]
    assert reserve(client, alice, files=files).status_code == 201


def test_an_administrator_can_have_every_record_written_again(client, alice):
    admin = enroll(client, "records-admin", "admin")
    first, second = pending(client, alice), pending(client, alice)
    write(client)
    for job_id in (first, second):
        (folder(client, job_id) / RECORD_NAME).unlink()
    response = client.post(f"{API}/admin/jobs/write-records", headers=admin["headers"])
    assert response.status_code == 200, response.text
    assert response.json()["queued"] == 2
    assert write(client) == 2
    assert record(client, first)["job"]["id"] == first


def test_only_an_administrator_may_ask(client, alice):
    response = client.post(f"{API}/admin/jobs/write-records", headers=alice["headers"])
    assert response.status_code == 403


def test_writing_all_at_once_counts_what_it_did(client, alice):
    job_id = pending(client, alice)
    reserve(client, alice)
    counts = write_all(client.app.state.db, client.app.state.settings)
    assert counts == {"written": 1, "missing": 1, "failed": 0}
    assert record(client, job_id)["job"]["id"] == job_id


def test_the_capabilities_say_records_are_kept(client, alice):
    features = client.get(f"{API}/capabilities", headers=alice["headers"]).json()["features"]
    assert "job_records" in features


def test_the_record_field_is_not_part_of_the_public_job(client, alice):
    job_id = pending(client, alice)
    response = client.get(f"{API}/jobs/{job_id}", headers=alice["headers"])
    assert "record_seq" not in response.json()
