"""A job record that cannot be written must not hold up the records of newer jobs."""

from job_server import records
from job_server.records import MAX_ATTEMPTS, RECORD_NAME, write_stale

from .test_queue_controls import pending


def stale(client, job_id):
    row = client.app.state.db.one("SELECT record_seq FROM jobs WHERE id=?", (job_id,))
    return row["record_seq"] <= 1


def test_a_failing_record_waits_and_newer_jobs_are_written(client, alice, monkeypatch):
    db, settings = client.app.state.db, client.app.state.settings
    broken = pending(client, alice)
    newer = pending(client, alice)
    real_write = records.write

    def write(db, settings, job):
        if job["id"] == broken:
            raise PermissionError("record held open")
        return real_write(db, settings, job)

    monkeypatch.setattr(records, "write", write)
    failures = {}
    # A batch of one: the failing, older job would otherwise take it every pass.
    assert write_stale(db, settings, limit=1, failures=failures) == 0
    assert write_stale(db, settings, limit=1, failures=failures) == 1
    assert (client.app.state.jobs.directory(newer) / RECORD_NAME).is_file()
    assert stale(client, broken) and failures[broken][0] == 1


def test_a_record_that_keeps_failing_waits_for_the_next_activity(client, alice, monkeypatch):
    db, settings = client.app.state.db, client.app.state.settings
    broken = pending(client, alice)

    def write(db, settings, job):
        raise PermissionError("record held open")

    monkeypatch.setattr(records, "write", write)
    failures = {}
    for attempt in range(1, MAX_ATTEMPTS):
        write_stale(db, settings, failures=failures)
        assert stale(client, broken) and failures[broken][0] == attempt
        failures[broken] = (attempt, 0)  # Its wait is over.
    write_stale(db, settings, failures=failures)
    assert not stale(client, broken) and broken not in failures


def test_record_checks_wait_for_new_activity(client, alice, monkeypatch):
    from job_server import maintenance
    from job_server.maintenance import Maintenance

    db, settings = client.app.state.db, client.app.state.settings
    keeper = Maintenance(db, client.app.state.jobs, settings)
    checks = []
    real = records.write_stale
    monkeypatch.setattr(records, "write_stale", lambda *a, **k: checks.append(1) or real(*a, **k))
    pending(client, alice)
    keeper.write_records()
    keeper.write_records()
    assert len(checks) == 1, "Nothing new happened, so the jobs were not compared again"
    newer = pending(client, alice)
    keeper.write_records()
    assert len(checks) == 2
    assert (client.app.state.jobs.directory(newer) / RECORD_NAME).is_file()
    monkeypatch.setattr(maintenance, "RECORD_BACKSTOP", 0)
    keeper.write_records()
    assert len(checks) == 3, "The full check still runs as a backstop"


def test_archive_check_reads_one_row_when_nothing_is_old(client):
    from job_server.maintenance import Maintenance

    keeper = Maintenance(client.app.state.db, client.app.state.jobs, client.app.state.settings)
    assert keeper.archive_events() == 0
