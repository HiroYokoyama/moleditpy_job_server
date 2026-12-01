"""fair_queue (on by default) lets owners take turns; off restores first come, first served."""

import time

import pytest

from job_server.settings import Settings

from .conftest import enroll
from .test_queue_controls import admin, change, launches, pending  # noqa: F401 (fixtures)


def submit_in_order(client, jobs):
    """Submit (identity, name) pairs with strictly increasing created_at."""
    identifiers = [pending(client, identity, name=name) for identity, name in jobs]
    with client.app.state.db.transaction() as c:
        for index, identifier in enumerate(identifiers):
            c.execute("UPDATE jobs SET created_at=? WHERE id=?", (index, identifier))
    return identifiers


def waiting_names(client, identity):
    response = client.get("/api/v1/queue", headers=identity["headers"])
    assert response.status_code == 200, response.text
    return [job["name"] for job in response.json()["waiting"]]


@pytest.fixture
def three_users(client, alice):
    return alice, enroll(client, "bob"), enroll(client, "carol")


def test_on_by_default():
    assert Settings().fair_queue is True


def test_off_keeps_submission_order(client, three_users):
    alice, bob, carol = three_users
    client.app.state.settings.fair_queue = False
    submit_in_order(client, [(alice, "a1"), (alice, "a2"), (alice, "a3"), (bob, "b1"), (carol, "c1")])
    assert waiting_names(client, alice) == ["a1", "a2", "a3", "b1", "c1"]


def test_owners_take_turns(client, three_users):
    alice, bob, carol = three_users
    client.app.state.settings.fair_queue = True
    submit_in_order(client, [
        (alice, "a1"), (alice, "a2"), (alice, "a3"), (bob, "b1"), (bob, "b2"), (carol, "c1"),
    ])
    assert waiting_names(client, alice) == ["a1", "b1", "c1", "a2", "b2", "a3"]


def test_jobs_ahead_follows_the_turns(client, three_users):
    alice, bob, _ = three_users
    client.app.state.settings.fair_queue = True
    a1, a2, a3, b1 = submit_in_order(client, [(alice, "a1"), (alice, "a2"), (alice, "a3"), (bob, "b1")])
    ahead = {
        job["id"]: job["queue_ahead"]
        for job in client.get("/api/v1/jobs", headers=alice["headers"]).json()
    }
    assert ahead == {a1: 0, a2: 2, a3: 3}
    assert client.get(f"/api/v1/jobs/{b1}", headers=bob["headers"]).json()["queue_ahead"] == 1


def test_the_dispatcher_starts_jobs_in_turn(client, three_users, launches):  # noqa: F811
    alice, bob, carol = three_users
    settings = client.app.state.settings
    settings.fair_queue = True
    settings.cpus = 4  # one core per job by default: room for exactly four
    settings.memory_mb = 1024 * 1024
    settings.max_active_per_user = 4
    a1, a2, a3, b1, c1 = submit_in_order(client, [
        (alice, "a1"), (alice, "a2"), (alice, "a3"), (bob, "b1"), (carol, "c1"),
    ])
    for _ in range(5):
        client.app.state.scheduler.tick()
    assert launches == [a1, b1, c1, a2]


def test_priority_still_comes_first(client, three_users, admin):  # noqa: F811
    alice, bob, _ = three_users
    client.app.state.settings.fair_queue = True
    _, _, b1, _ = submit_in_order(client, [(alice, "a1"), (alice, "a2"), (bob, "b1"), (bob, "b2")])
    assert change(client, admin, b1, "priority", {"priority": 10}).status_code == 200
    assert waiting_names(client, alice) == ["b1", "a1", "b2", "a2"]


def test_a_held_job_does_not_use_its_owners_turn(client, three_users):
    alice, bob, _ = three_users
    client.app.state.settings.fair_queue = True
    a1, *_ = submit_in_order(client, [(alice, "a1"), (alice, "a2"), (bob, "b1"), (bob, "b2")])
    with client.app.state.db.transaction() as c:
        c.execute("UPDATE jobs SET held=1 WHERE id=?", (a1,))
    names = waiting_names(client, alice)
    # a2 is alice's first runnable job, so it shares the first turn with b1.
    assert names.index("a2") < names.index("b2")


def test_running_jobs_count_towards_the_turn(client, three_users):
    alice, bob, _ = three_users
    client.app.state.settings.fair_queue = True
    a1, *_ = submit_in_order(client, [(alice, "a1"), (alice, "a2"), (bob, "b1"), (bob, "b2")])
    with client.app.state.db.transaction() as c:
        c.execute("UPDATE jobs SET state='RUNNING' WHERE id=?", (a1,))
    # alice already runs a1, so bob's first job comes before her second.
    assert waiting_names(client, alice) == ["b1", "a2", "b2"]


def finish_long_ago(client, identity, name, ran_hours, ended_hours_ago, state="DONE"):
    """A finished job of identity that ran ran_hours and ended ended_hours_ago."""
    identifier = pending(client, identity, name=name)
    now = time.time()
    ended = now - ended_hours_ago * 3600
    with client.app.state.db.transaction() as c:
        c.execute(
            "UPDATE jobs SET state=?,started_at=?,ended_at=? WHERE id=?",
            (state, ended - ran_hours * 3600, ended, identifier),
        )
    return identifier


def test_a_long_job_sends_its_owner_behind_everyone_for_the_cooldown(client, three_users):
    alice, bob, carol = three_users
    client.app.state.settings.fair_queue = True
    finish_long_ago(client, alice, "long", ran_hours=80, ended_hours_ago=1)
    submit_in_order(client, [(alice, "a1"), (bob, "b1"), (bob, "b2"), (carol, "c1")])
    assert waiting_names(client, alice) == ["b1", "c1", "b2", "a1"]
    listed = client.get("/api/v1/queue", headers=bob["headers"]).json()["waiting"]
    assert [job["cooldown"] for job in listed] == [False, False, False, True]


def test_the_cooldown_ends_and_short_jobs_do_not_count(client, three_users):
    alice, bob, _ = three_users
    client.app.state.settings.fair_queue = True
    finish_long_ago(client, alice, "long but over", ran_hours=80, ended_hours_ago=49)
    finish_long_ago(client, bob, "recent but short", ran_hours=71, ended_hours_ago=1)
    submit_in_order(client, [(alice, "a1"), (bob, "b1")])
    assert waiting_names(client, alice) == ["a1", "b1"]


def test_zero_turns_the_cooldown_off(client, three_users):
    alice, bob, _ = three_users
    settings = client.app.state.settings
    settings.fair_queue = True
    settings.long_job_cooldown_hours = 0
    finish_long_ago(client, alice, "long", ran_hours=80, ended_hours_ago=1)
    submit_in_order(client, [(alice, "a1"), (bob, "b1")])
    assert waiting_names(client, alice) == ["a1", "b1"]


def test_a_cooling_owner_still_runs_when_nobody_else_waits(client, three_users, launches):  # noqa: F811
    alice, bob, _ = three_users
    settings = client.app.state.settings
    settings.fair_queue = True
    settings.cpus = 4  # one core per job by default
    settings.memory_mb = 1024 * 1024
    settings.max_active_per_user = 4
    finish_long_ago(client, alice, "long", ran_hours=80, ended_hours_ago=1)
    a1, b1 = submit_in_order(client, [(alice, "a1"), (bob, "b1")])
    for _ in range(2):
        client.app.state.scheduler.tick()
    assert launches == [b1, a1]


def test_cooldown_settings_are_validated():
    assert (Settings().long_job_hours, Settings().long_job_cooldown_hours) == (72, 48)
    with pytest.raises(ValueError):
        Settings(long_job_cooldown_hours=-1).validate()
    with pytest.raises(ValueError):
        Settings(long_job_hours=0).validate()


@pytest.mark.parametrize("state", ["FAILED", "CANCELLED", "LOST"])
def test_a_long_job_counts_however_it_ended(client, three_users, state):
    alice, bob, _ = three_users
    client.app.state.settings.fair_queue = True
    finish_long_ago(client, alice, "long", ran_hours=80, ended_hours_ago=1, state=state)
    submit_in_order(client, [(alice, "a1"), (bob, "b1")])
    assert waiting_names(client, alice) == ["b1", "a1"]
