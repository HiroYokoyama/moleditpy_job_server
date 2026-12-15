import subprocess

import pytest

from job_server.executor import wsl


class Launcher:
    """A wsl.exe process that has or has not ended."""

    def __init__(self, ended):
        self.ended, self.waited = ended, False

    def poll(self):
        return 1 if self.ended else None

    def wait(self, timeout=None):
        self.waited = True
        return 1


@pytest.fixture
def kills(monkeypatch):
    calls = []

    def run(settings, *args, **kwargs):
        calls.append(args)
        if args[1] == "-KILL":
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(wsl, "run", run)
    return calls


def test_a_launcher_that_ended_without_starting_the_job_has_nothing_to_stop(tmp_path, kills):
    # The launcher exits before writing the file when it cannot enter the work folder.
    launcher = Launcher(ended=True)
    wsl.terminate(None, launcher, tmp_path / ".server_process", grace=0)
    assert kills == [] and launcher.waited


def test_a_group_recorded_while_waiting_is_stopped(tmp_path, kills, monkeypatch):
    pidfile = tmp_path / ".server_process"
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            pidfile.write_text("4321\n")  # wsl.exe took a moment to start the job.

    monkeypatch.setattr(wsl.time, "sleep", sleep)
    launcher = Launcher(ended=False)
    wsl.terminate(None, launcher, pidfile, grace=0)
    assert [call[1:] for call in kills] == [("-TERM", "--", "-4321"), ("-KILL", "--", "-4321")]
    assert launcher.waited


def test_a_running_launcher_that_never_records_its_group_is_reported(tmp_path, kills):
    # Uncertain: the job may be running, so the caller leaves it for a recheck.
    with pytest.raises(FileNotFoundError):
        wsl.terminate(None, Launcher(ended=False), tmp_path / ".server_process", wait=0.3)
    assert kills == []
