import time

import pytest
from fastapi.testclient import TestClient

from job_server.api import create_app
from job_server.auth import SHARED_ADDRESS_LIMIT
from job_server.settings import Settings

from .conftest import enroll

API = "/api/v1"


@pytest.fixture
def served(tmp_path):
    """A server reached the way Tailscale Serve reaches it: every client from loopback."""
    settings = Settings(data_dir=str(tmp_path), cpus=2, memory_mb=1024)
    with TestClient(create_app(settings, dispatch=False), client=("127.0.0.1", 50000)) as client:
        yield client


def login(client, username, password="a-wrong-guess"):
    return client.post(
        API + "/auth/login", json={"username": username, "password": password}
    ).status_code


def test_one_users_password_guesses_do_not_lock_out_others_behind_serve(served):
    alice, bob = enroll(served, "alice"), enroll(served, "bob")
    served.app.state.auth.attempts.clear()
    assert [login(served, "alice") for _ in range(20)] == [401] * 20
    assert login(served, "alice") == 429
    assert login(served, "alice", "example-password-123") == 429
    assert login(served, "bob", "example-password-123") == 200
    challenge = served.post(API + "/auth/challenge", json={"device_id": bob["device_id"]})
    assert challenge.status_code == 200
    assert served.get(API + "/jobs", headers=alice["headers"]).status_code == 200


def test_one_devices_failures_do_not_lock_out_other_devices_behind_serve(served):
    alice = enroll(served, "alice")
    served.app.state.auth.attempts.clear()
    for _ in range(20):
        response = served.post(API + "/auth/challenge", json={"device_id": "unknown"})
        assert response.status_code == 401
    assert served.post(API + "/auth/challenge", json={"device_id": "unknown"}).status_code == 429
    for _ in range(12):
        # A sign-in is a challenge and a token; both count for this device only.
        enroll_again = served.post(API + "/auth/challenge", json={"device_id": alice["device_id"]})
        assert enroll_again.status_code == 200


def test_the_shared_address_still_has_an_overall_limit(served):
    auth = served.app.state.auth
    auth.attempts.clear()
    assert [login(served, f"user{index}") for index in range(3)] == [401] * 3
    assert len(auth.attempts["127.0.0.1"]) == 3
    # Filled directly: two hundred password checks can outlast the one-minute window.
    auth.attempts["127.0.0.1"].extend([time.monotonic()] * (SHARED_ADDRESS_LIMIT - 3))
    assert login(served, "someone-else") == 429
    assert (
        "127.0.0.1 user:someone-else" not in auth.attempts
        or not (auth.attempts["127.0.0.1 user:someone-else"])
    )


def test_a_lan_address_keeps_one_bucket_for_every_account(client):
    enroll(client, "alice")
    client.app.state.auth.attempts.clear()
    assert [login(client, f"user{index}") for index in range(20)] == [401] * 20
    assert login(client, "alice", "example-password-123") == 429
