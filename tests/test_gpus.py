"""GPUs are reserved by count and pinned by device index, NVIDIA only."""

import json

import pytest

from job_server import gpus
from job_server.core import build_wrapper
from job_server.settings import Settings

from .test_queue_controls import admin, change, launches, pending  # noqa: F401


def spec_of(client, identifier):
    return json.loads(client.app.state.db.one("SELECT spec FROM jobs WHERE id=?", (identifier,))["spec"])


@pytest.fixture
def two_gpus(client):
    settings = client.app.state.settings
    settings.cpus, settings.memory_mb, settings.gpus, settings.max_active_per_user = 8, 8192, 2, 5
    return settings


def test_a_job_waits_for_a_free_gpu_and_never_shares_one(client, alice, launches, two_gpus):  # noqa: F811
    request = {"cpus_per_task": 1, "memory_mb": 0, "gpus": 1}
    first, second, third = (pending(client, alice, resources=request) for _ in range(3))
    for _ in range(4):
        client.app.state.scheduler.tick()
    assert launches == [first, second]
    devices = [spec_of(client, j)["resources"]["gpu_devices"] for j in (first, second)]
    assert sorted(devices) == [[0], [1]]
    assert client.app.state.db.one("SELECT state FROM jobs WHERE id=?", (third,))["state"] == "PENDING"
    resources = client.app.state.scheduler.resources()
    assert (resources["gpus"], resources["reserved_gpus"], resources["free_gpus"]) == (2, 2, 0)


def test_a_freed_gpu_goes_to_the_next_job(client, alice, launches, two_gpus):  # noqa: F811
    request = {"cpus_per_task": 1, "memory_mb": 0, "gpus": 1}
    first, second, third = (pending(client, alice, resources=request) for _ in range(3))
    for _ in range(3):
        client.app.state.scheduler.tick()
    freed = spec_of(client, first)["resources"]["gpu_devices"]
    with client.app.state.db.transaction() as c:
        c.execute("UPDATE jobs SET state='DONE' WHERE id=?", (first,))
    client.app.state.scheduler.tick()
    assert launches[-1] == third
    assert spec_of(client, third)["resources"]["gpu_devices"] == freed


def test_a_job_without_gpus_is_untouched_by_them(client, alice, launches, two_gpus):  # noqa: F811
    plain = pending(client, alice, resources={"cpus_per_task": 1, "memory_mb": 0})
    client.app.state.scheduler.tick()
    assert launches == [plain]
    resources = spec_of(client, plain)["resources"]
    assert resources.get("gpus", 0) == 0 and "gpu_devices" not in resources


def test_more_gpus_than_the_server_has_is_refused(client, alice, two_gpus):
    from .conftest import reserve

    response = reserve(client, alice, resources={"cpus_per_task": 1, "memory_mb": 0, "gpus": 3})
    assert response.status_code == 422


def test_a_server_without_gpus_refuses_a_gpu_job(client, alice):
    from .conftest import reserve

    response = reserve(client, alice, resources={"cpus_per_task": 1, "memory_mb": 0, "gpus": 1})
    assert response.status_code == 422


def test_capabilities_advertise_gpus(client, alice):
    body = client.get("/api/v1/capabilities", headers=alice["headers"]).json()
    assert "gpus" in body["features"]
    assert body["resources"]["gpus"] == 0


def test_editing_cores_alone_keeps_the_gpu_count(client, admin, alice, two_gpus):  # noqa: F811
    job = pending(client, alice, resources={"cpus_per_task": 1, "memory_mb": 0, "gpus": 2})
    response = change(client, admin, job, "resources", {"cpus_per_task": 2, "memory_mb": 0})
    assert response.status_code == 200, response.text
    assert spec_of(client, job)["resources"]["gpus"] == 2
    response = change(client, admin, job, "resources", {"cpus_per_task": 2, "memory_mb": 0, "gpus": 1})
    assert response.status_code == 200
    assert spec_of(client, job)["resources"]["gpus"] == 1
    response = change(client, admin, job, "resources", {"cpus_per_task": 2, "memory_mb": 0, "gpus": 3})
    assert response.status_code == 422


def test_a_running_jobs_gpu_count_is_fixed(client, admin, alice, launches, two_gpus):  # noqa: F811
    job = pending(client, alice, resources={"cpus_per_task": 1, "memory_mb": 0, "gpus": 1})
    client.app.state.scheduler.tick()
    response = change(client, admin, job, "resources", {"cpus_per_task": 1, "memory_mb": 0, "gpus": 2})
    assert response.status_code == 409


def test_a_forced_job_shares_rather_than_starting_short():
    assert gpus.allocate(2, 2, {0, 1}) is None
    assert gpus.allocate(2, 2, {1}, forced=True) == [0, 1]
    assert gpus.allocate(1, 0, set(), forced=True) == []
    assert gpus.allocate(0, 0, set()) == []


@pytest.mark.parametrize(
    "windows, line",
    [(False, "export CUDA_VISIBLE_DEVICES=1,3"), (True, "$env:CUDA_VISIBLE_DEVICES = '1,3'")],
)
def test_the_wrapper_pins_the_job_to_its_devices(windows, line, tmp_path):
    spec = {
        "name": "job",
        "command": "mycommand",
        "files": [],
        "resources": {
            "cpus_per_task": 1,
            "memory_mb": 0,
            "walltime_seconds": 0,
            "gpus": 2,
            "gpu_devices": [1, 3],
        },
    }
    wrapper, payload = build_wrapper(spec, str(tmp_path), windows)
    script = payload if windows else wrapper
    assert line in script
    assert script.index(line) < script.index("mycommand")


def test_no_devices_means_no_environment_line(tmp_path):
    spec = {
        "name": "job",
        "command": "mycommand",
        "files": [],
        "resources": {"cpus_per_task": 1, "memory_mb": 0, "walltime_seconds": 0},
    }
    wrapper, _ = build_wrapper(spec, str(tmp_path), False)
    assert "CUDA_VISIBLE_DEVICES" not in wrapper


def test_nvidia_smi_output_is_read():
    text = "0, 87, 10240, 24576, NVIDIA RTX 4090\n1, [N/A], 0, 24576, NVIDIA RTX 4090\nrubbish\n"
    rows = gpus.parse_readings(text)
    assert [row["index"] for row in rows] == [0, 1]
    assert rows[0]["utilization_percent"] == 87
    assert rows[0]["memory_total_mb"] == 24576
    assert rows[1]["utilization_percent"] is None
    assert rows[0]["name"] == "NVIDIA RTX 4090"


def test_no_nvidia_smi_means_no_gpus(monkeypatch):
    monkeypatch.setattr(gpus, "_nvidia_smi", lambda: None)
    monkeypatch.setattr(gpus, "_cached", (0.0, None))
    assert gpus.readings() == [] and gpus.count() == 0


def test_resources_report_gpu_usage(client, alice, monkeypatch):
    monkeypatch.setattr(gpus, "readings", lambda: [{"index": 0, "utilization_percent": 5}])
    body = client.get("/api/v1/system/resources", headers=alice["headers"]).json()
    assert body["gpu_usage"] == [{"index": 0, "utilization_percent": 5}]


@pytest.mark.parametrize("value", [-1, 65, "2", True])
def test_the_gpu_setting_is_validated(value, tmp_path):
    settings = Settings(data_dir=str(tmp_path), gpus=value)
    with pytest.raises(ValueError):
        settings.validate()
