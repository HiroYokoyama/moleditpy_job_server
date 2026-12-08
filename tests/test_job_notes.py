"""A job's note and its number: free text for its owner, and a server-wide count.

The note is whatever the submitter (a person or an AI agent) wants to keep
with the job. The server stores and shows it, in the shared queue too, and
never interprets it.
"""

import pytest

from job_server.schemas import NOTE_MAX

from .conftest import enroll, reserve
from .test_queue_controls import pending

API = "/api/v1"


def job(client, identity, job_id):
    response = client.get(f"{API}/jobs/{job_id}", headers=identity["headers"])
    assert response.status_code == 200, response.text
    return response.json()


def test_a_note_given_at_submission_is_kept_with_the_job(client, alice):
    job_id = pending(client, alice, note="about 3 h\nsecond line")
    assert job(client, alice, job_id)["spec"]["note"] == "about 3 h\nsecond line"


def test_a_job_submitted_without_a_note_has_an_empty_one(client, alice):
    job_id = pending(client, alice)
    assert job(client, alice, job_id)["spec"]["note"] == ""


def test_the_capabilities_advertise_notes_and_numbers(client, alice):
    features = client.get(f"{API}/capabilities", headers=alice["headers"]).json()["features"]
    assert "job_notes" in features and "job_numbers" in features


@pytest.mark.parametrize("note", ["x" * (NOTE_MAX + 1), "nul\0byte", 42, None])
def test_an_invalid_note_is_refused(client, alice, note):
    assert reserve(client, alice, note=note).status_code == 400


def test_a_note_of_the_largest_size_is_accepted(client, alice):
    job_id = pending(client, alice, note="x" * NOTE_MAX)
    assert len(job(client, alice, job_id)["spec"]["note"]) == NOTE_MAX


def test_the_owner_can_change_the_note_and_it_is_recorded(client, alice):
    job_id = pending(client, alice, note="first guess")
    response = client.post(
        f"{API}/jobs/{job_id}/note", json={"note": "revised"}, headers=alice["headers"]
    )
    assert response.status_code == 200, response.text
    assert response.json()["spec"]["note"] == "revised"
    assert job(client, alice, job_id)["spec"]["note"] == "revised"
    event = client.app.state.db.one(
        "SELECT actor,details FROM events WHERE event='job_note_changed' AND job_id=?", (job_id,)
    )
    assert event["actor"] == alice["user"]["id"] and "first guess" in event["details"]


def test_an_administrator_can_change_anyones_note(client, alice):
    admin = enroll(client, "note-admin", "admin")
    job_id = pending(client, alice)
    response = client.post(
        f"{API}/jobs/{job_id}/note", json={"note": "checked"}, headers=admin["headers"]
    )
    assert response.status_code == 200, response.text
    assert job(client, alice, job_id)["spec"]["note"] == "checked"


def test_a_finished_job_can_still_be_annotated(client, alice):
    job_id = pending(client, alice)
    with client.app.state.db.transaction() as connection:
        connection.execute("UPDATE jobs SET state='DONE' WHERE id=?", (job_id,))
    response = client.post(
        f"{API}/jobs/{job_id}/note", json={"note": "ok"}, headers=alice["headers"]
    )
    assert response.status_code == 200, response.text


def test_everyone_sees_the_note_in_the_shared_queue_but_only_the_owner_changes_it(client, alice):
    bob = enroll(client, "bob")
    job_id = pending(client, alice, note="shared note")
    waiting = client.get(f"{API}/queue", headers=bob["headers"]).json()["waiting"]
    assert [(entry["note"], entry["job_id"]) for entry in waiting] == [("shared note", None)]
    response = client.post(
        f"{API}/jobs/{job_id}/note", json={"note": "bob"}, headers=bob["headers"]
    )
    assert response.status_code == 404
    assert job(client, alice, job_id)["spec"]["note"] == "shared note"


def test_an_invalid_note_change_is_refused(client, alice):
    job_id = pending(client, alice)
    for body in ({"note": "x" * (NOTE_MAX + 1)}, {"note": 1}, {}, {"note": "a", "extra": 1}):
        response = client.post(f"{API}/jobs/{job_id}/note", json=body, headers=alice["headers"])
        assert response.status_code == 400, body


def test_jobs_are_numbered_oldest_first_across_all_users(client, alice):
    admin = enroll(client, "number-admin", "admin")
    bob = enroll(client, "bob")
    first = pending(client, alice, name="first")
    second = pending(client, bob, name="second")
    third = pending(client, alice, name="third")
    listed = client.get(f"{API}/admin/jobs", headers=admin["headers"]).json()
    assert [(j["id"], j["number"]) for j in listed] == [(third, 3), (second, 2), (first, 1)]
    # A user's own list keeps the server-wide numbers, so "job 3" means the same job.
    own = client.get(f"{API}/jobs", headers=alice["headers"]).json()
    assert [(j["id"], j["number"]) for j in own] == [(third, 3), (first, 1)]


def test_numbers_stay_the_same_on_later_pages(client, alice):
    admin = enroll(client, "page-admin", "admin")
    ids = [pending(client, alice, name=f"job {index}") for index in range(5)]
    page = client.get(f"{API}/admin/jobs?limit=2&offset=2", headers=admin["headers"]).json()
    assert [(j["id"], j["number"]) for j in page] == [(ids[2], 3), (ids[1], 2)]


def test_an_empty_list_has_no_numbers_to_give(client, alice):
    assert client.get(f"{API}/jobs", headers=alice["headers"]).json() == []
