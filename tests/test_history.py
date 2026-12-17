"""Server load is recorded on the server, so trend lines exist before anyone looks."""

from job_server.history import FIELDS, INTERVAL, KEEP_SECONDS, ResourceHistory, share


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def history(clock, **usage):
    resources = {
        "running": 2,
        "pending": 1,
        "reserved_cpus": 3,
        "cpus": 4,
        "reserved_memory_mb": 512,
        "memory_mb": 2048,
    }
    reading = {"cpu_percent": 41.5, "memory_percent": 63.0, **usage}
    return ResourceHistory(lambda: resources, lambda: reading, clock=clock)


def test_a_sample_records_load_and_reserved_shares():
    clock = Clock()
    recorder = history(clock)
    row = recorder.sample()
    assert dict(zip(FIELDS, row)) == {
        "time": clock.now,
        "running": 2,
        "pending": 1,
        "cpu_percent": 41.5,
        "memory_percent": 63.0,
        "reserved_cpu_percent": 75.0,
        "reserved_memory_percent": 25.0,
        # A PC without GPUs records none.
        "gpu_percents": None,
        "reserved_gpu_percent": None,
    }


def test_since_returns_only_newer_samples_within_the_kept_window():
    clock = Clock()
    recorder = history(clock)
    for _ in range(5):
        recorder.sample()
        clock.now += INTERVAL
    first = recorder.since()["samples"]
    assert len(first) == 5
    assert recorder.since(first[2][0])["samples"] == first[3:]
    clock.now += KEEP_SECONDS
    assert recorder.since()["samples"] == [], "Nothing older than the kept window is returned"


def test_unknown_usage_is_recorded_as_none():
    clock = Clock()
    row = history(clock, cpu_percent=None, memory_percent=None).sample()
    assert row[3] is None and row[4] is None
    assert share(1, 0) is None and share(None, 4) is None and share(9, 4) == 100.0


def test_the_endpoint_needs_a_session_and_returns_the_scheduler_history(client, alice):
    scheduler = client.app.state.scheduler
    scheduler.history.sample()
    assert client.get("/api/v1/system/resources/history").status_code == 401
    data = client.get("/api/v1/system/resources/history", headers=alice["headers"]).json()
    assert data["interval"] == INTERVAL and data["fields"] == list(FIELDS)
    assert isinstance(data["now"], float), (
        "The reply carries the server's time for the browser's plots"
    )
    assert len(data["samples"]) >= 1
    later = client.get(
        f"/api/v1/system/resources/history?since={data['samples'][-1][0]}", headers=alice["headers"]
    ).json()
    assert later["samples"] == []


def test_older_load_is_kept_as_coarser_averages_up_to_three_months():
    from job_server.history import FINE_SECONDS, TIERS

    clock = Clock()
    running = iter(range(10**6))
    recorder = ResourceHistory(
        lambda: {"running": next(running) % 7, "pending": 0, "cpus": 4, "memory_mb": 1},
        lambda: {"cpu_percent": 50.0, "memory_percent": 20.0},
        clock=clock,
    )
    # A minute apart is enough to close every period; 100 days outlasts the longest.
    for _ in range(100 * 24 * 60):
        recorder.sample()
        clock.now += 60
    reply = recorder.since()
    rows, now = reply["samples"], reply["now"]
    times = [row[0] for row in rows]
    assert times == sorted(times) and len(set(times)) == len(times)
    assert times[0] >= now - KEEP_SECONDS
    assert len(rows) < 6000, "Three months stay a few thousand rows"
    assert [period for _start, period in reply["resolution"]] == [7200, 1800, 300, 60]
    for (start, period), (end, _) in zip(
        reply["resolution"], reply["resolution"][1:] + [[now - FINE_SECONDS, None]]
    ):
        band = [when for when in times if start <= when < end]
        assert all(b - a == period for a, b in zip(band, band[1:])), period
    assert {row[3] for row in rows} == {50.0}, "Percentages are averaged"
    # Half-hour rows each stand for thirty samples counting 0 to 6 over and over.
    assert all(row[1] == 6 for row in rows if row[0] < now - 7 * 86400), (
        "Queue counts keep their peak, so a short burst still shows"
    )
    assert recorder.since(times[-2])["samples"] == rows[-1:]
    assert len(TIERS) == 4


def test_thin_reduces_collected_samples_to_the_server_bands():
    from job_server.history import thin

    now = 1_000_000.0
    rows = [(now - age, 1, 0, 10.0, 10.0, 0.0, 0.0, None, None) for age in range(86400, -1, -10)]
    thinned = thin(rows, now)
    old = [row[0] for row in thinned if now - 86400 < row[0] < now - 6 * 3600]
    # The minute cut by the six-hour edge is the only short one.
    assert all(b - a == 60 for a, b in zip(old[:-1], old[1:-1]))
    assert len(thinned) < len(rows) / 2
    assert thin(thinned, now) == thinned, "Thinning twice changes nothing"
