"""Editing a waiting job's predecessor (after_job / chain_any) after submission."""

from .conftest import enroll
from .test_queue_controls import pending

API = "/api/v1"


def test_capabilities_advertise_edit_dependencies(client, alice):
    features = client.get(f"{API}/capabilities", headers=alice["headers"]).json()["features"]
    assert "edit_dependencies" in features


def test_owner_can_set_change_and_clear_dependency_on_waiting_job(client, alice):
    first = pending(client, alice, name="step-1")
    second = pending(client, alice, name="step-2")

    reply = client.post(
        f"{API}/jobs/{second}/dependency",
        json={"after_job": first, "chain_any": True},
        headers=alice["headers"],
    )
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["spec"]["after_job"] == first
    assert body["spec"]["chain_any"] is True
    assert body["display_state"] == "PENDING"

    cleared = client.post(
        f"{API}/jobs/{second}/dependency",
        json={"after_job": None, "chain_any": True},
        headers=alice["headers"],
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["spec"]["after_job"] is None
    assert cleared.json()["spec"]["chain_any"] is False
    assert cleared.json()["display_state"] == "QUEUED"


def test_clearing_failed_predecessor_unblocks_blocked_job(client, alice):
    first = pending(client, alice, name="failed-step")
    second = pending(client, alice, name="blocked-step", after_job=first)
    with client.app.state.db.transaction() as c:
        c.execute("UPDATE jobs SET state='FAILED' WHERE id=?", (first,))

    before = client.get(f"{API}/jobs/{second}", headers=alice["headers"]).json()
    assert before["display_state"] == "BLOCKED"

    # Switching chain_any to True or clearing after_job both unblock it.
    chained = client.post(
        f"{API}/jobs/{second}/dependency",
        json={"after_job": first, "chain_any": True},
        headers=alice["headers"],
    )
    assert chained.status_code == 200
    assert chained.json()["display_state"] == "QUEUED"

    cleared = client.post(
        f"{API}/jobs/{second}/dependency",
        json={"after_job": "", "chain_any": False},
        headers=alice["headers"],
    )
    assert cleared.status_code == 200
    assert cleared.json()["spec"]["after_job"] is None
    assert cleared.json()["display_state"] == "QUEUED"


def test_dependency_cycles_and_self_dependency_are_refused(client, alice):
    job_a = pending(client, alice, name="a")
    job_b = pending(client, alice, name="b", after_job=job_a)
    job_c = pending(client, alice, name="c", after_job=job_b)

    self_dep = client.post(
        f"{API}/jobs/{job_a}/dependency",
        json={"after_job": job_a, "chain_any": False},
        headers=alice["headers"],
    )
    assert self_dep.status_code == 422
    assert self_dep.json()["code"] == "dependency_cycle"

    two_hop = client.post(
        f"{API}/jobs/{job_a}/dependency",
        json={"after_job": job_b, "chain_any": False},
        headers=alice["headers"],
    )
    assert two_hop.status_code == 422
    assert two_hop.json()["code"] == "dependency_cycle"

    three_hop = client.post(
        f"{API}/jobs/{job_a}/dependency",
        json={"after_job": job_c, "chain_any": False},
        headers=alice["headers"],
    )
    assert three_hop.status_code == 422
    assert three_hop.json()["code"] == "dependency_cycle"


def test_only_pending_jobs_can_change_dependency(client, alice):
    first = pending(client, alice, name="first")
    second = pending(client, alice, name="second")
    with client.app.state.db.transaction() as c:
        c.execute("UPDATE jobs SET state='RUNNING' WHERE id=?", (second,))

    reply = client.post(
        f"{API}/jobs/{second}/dependency",
        json={"after_job": first, "chain_any": False},
        headers=alice["headers"],
    )
    assert reply.status_code == 409
    assert reply.json()["code"] == "job_not_pending"


def test_non_admin_cannot_reference_or_edit_another_users_job(client, alice):
    bob = enroll(client, "bob", "user")
    admin = enroll(client, "admin", "admin")
    alice_job = pending(client, alice, name="alice-job")
    bob_job = pending(client, bob, name="bob-job")

    foreign_dep = client.post(
        f"{API}/jobs/{alice_job}/dependency",
        json={"after_job": bob_job, "chain_any": False},
        headers=alice["headers"],
    )
    assert foreign_dep.status_code == 404
    assert foreign_dep.json()["code"] == "dependency_missing"

    foreign_edit = client.post(
        f"{API}/jobs/{bob_job}/dependency",
        json={"after_job": None, "chain_any": False},
        headers=alice["headers"],
    )
    assert foreign_edit.status_code == 404

    admin_edit = client.post(
        f"{API}/jobs/{bob_job}/dependency",
        json={"after_job": alice_job, "chain_any": False},
        headers=admin["headers"],
    )
    assert admin_edit.status_code == 200
    assert admin_edit.json()["spec"]["after_job"] == alice_job
