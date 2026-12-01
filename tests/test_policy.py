"""Jobs from Job Manager's Local API need a recent confirmation of the server's policy page."""

import hashlib
import time
import uuid

import pytest

from job_server.policy import page_text
from job_server.settings import Settings
from .conftest import enroll

URL = "http://policy.example/rules/"
PAGE = b"<html><head><style>p{}</style></head><body><h1>Rules</h1><p>Use at most 8 cores.</p></body></html>"


class Page:
    """A stand-in for the policy page: its content can change or go missing."""

    def __init__(self, content=PAGE):
        self.content, self.calls = content, 0

    def __call__(self, url):
        assert url == URL
        self.calls += 1
        if self.content is None:
            raise OSError("unreachable")
        return self.content, "text/html; charset=utf-8"


@pytest.fixture
def page(client):
    client.app.state.settings.policy_url = URL
    fake = Page()
    client.app.state.policy.fetcher = fake
    return fake


def submit(client, identity, origin="local-api"):
    headers = {**identity["headers"], "Idempotency-Key": str(uuid.uuid4())}
    if origin:
        headers["X-Job-Origin"] = origin
    return client.post(
        "/api/v1/jobs", json={"name": "example", "command": "echo hello", "files": []}, headers=headers
    )


def acknowledge(client, identity, digest=None):
    if digest is None:
        digest = client.get("/api/v1/policy", headers=identity["headers"]).json()["sha256"]
    return client.post("/api/v1/policy/ack", json={"sha256": digest}, headers=identity["headers"])


def test_no_policy_by_default(client, alice):
    assert Settings().policy_url == ""
    assert client.get("/api/v1/policy", headers=alice["headers"]).json() == {"enabled": False}
    assert submit(client, alice).status_code == 201


def test_the_policy_is_served_as_text_with_its_digest(client, alice, page):
    policy = client.get("/api/v1/policy", headers=alice["headers"]).json()
    assert policy["enabled"] is True and policy["url"] == URL
    assert policy["sha256"] == hashlib.sha256(PAGE).hexdigest()
    assert policy["text"] == "Rules\nUse at most 8 cores."
    assert policy["ack_hours"] == 24
    capabilities = client.get("/api/v1/capabilities", headers=alice["headers"]).json()
    assert "policy_ack" in capabilities["features"] and capabilities["policy_url"] == URL


def test_a_local_api_job_needs_a_confirmation(client, alice, page):
    refused = submit(client, alice)
    assert refused.status_code == 428
    assert refused.json()["code"] == "policy_ack_required"
    assert URL in refused.json()["message"]
    assert acknowledge(client, alice).status_code == 200
    assert submit(client, alice).status_code == 201


def test_jobs_submitted_by_hand_are_not_asked(client, alice, page):
    assert submit(client, alice, origin=None).status_code == 201


def test_a_confirmation_belongs_to_one_user_and_device(client, alice, page):
    bob = enroll(client, "bob")
    assert acknowledge(client, alice).status_code == 200
    assert submit(client, bob).status_code == 428


def test_a_confirmation_lasts_ack_hours(client, alice, page):
    assert acknowledge(client, alice).status_code == 200
    with client.app.state.db.transaction() as c:
        c.execute("UPDATE policy_acks SET acked_at=?", (time.time() - 25 * 3600,))
    assert submit(client, alice).status_code == 428


def test_a_changed_page_needs_a_new_confirmation(client, alice, page):
    assert acknowledge(client, alice).status_code == 200
    old = client.get("/api/v1/policy", headers=alice["headers"]).json()["sha256"]
    page.content = PAGE.replace(b"8 cores", b"4 cores")
    with client.app.state.db.transaction() as c:  # the hourly refresh is due
        c.execute("UPDATE metadata SET value='0' WHERE key='policy_fetched_at'")
    assert submit(client, alice).status_code == 428
    stale = acknowledge(client, alice, old)
    assert stale.status_code == 409 and stale.json()["code"] == "policy_changed"
    assert acknowledge(client, alice).status_code == 200
    assert submit(client, alice).status_code == 201


def test_the_page_is_fetched_at_most_hourly(client, alice, page):
    for _ in range(3):
        client.get("/api/v1/policy", headers=alice["headers"])
    assert page.calls == 1


def test_an_unreachable_page_keeps_the_last_copy(client, alice, page):
    assert acknowledge(client, alice).status_code == 200
    page.content = None
    with client.app.state.db.transaction() as c:
        c.execute("UPDATE metadata SET value='0' WHERE key='policy_fetched_at'")
    assert submit(client, alice).status_code == 201


def test_a_page_never_fetched_refuses_local_api_jobs(client, alice, page):
    page.content = None
    refused = submit(client, alice)
    assert refused.status_code == 503 and refused.json()["code"] == "policy_unavailable"
    assert submit(client, alice, origin=None).status_code == 201


def test_a_confirmation_needs_a_well_formed_digest(client, alice, page):
    assert acknowledge(client, alice, "not-a-digest").status_code == 400


def test_settings_check_the_policy_address():
    Settings(policy_url=URL).validate()
    with pytest.raises(ValueError):
        Settings(policy_url="file:///etc/passwd").validate()
    with pytest.raises(ValueError):
        Settings(policy_ack_hours=0).validate()


def test_plain_text_pages_are_kept_as_they_are():
    assert page_text(b"line 1\nline 2", "text/plain") == "line 1\nline 2"
