"""{1}, {2}, ... and {all} name the uploaded files in manifest order.

Job Manager and the web page both send several files and number them in the
order they are listed; the server once substituted only {1}, so {2} reached
the program as a literal file name.
"""

import hashlib
import os
import subprocess

import pytest

from job_server.core import build_wrapper
from .conftest import reserve
from .test_execution import wait_job

API = "/api/v1"


def spec(command, *paths):
    return {
        "name": "job",
        "command": command,
        "files": [{"path": path} for path in paths],
        "resources": {"cpus_per_task": 1, "memory_mb": 512, "walltime_seconds": 30},
    }


def payload(command, *paths, windows=False):
    script, separate = build_wrapper(spec(command, *paths), "/job/work", windows)
    if windows:
        return separate.splitlines()[2]
    return next(line for line in script.splitlines() if line.lstrip().startswith("run"))


def test_numbered_files_follow_manifest_order_with_folders_kept():
    line = payload("run {2} {1} {3}", "b.inp", "sub dir/a.xyz", "c.txt")
    assert line.strip() == "run 'sub dir/a.xyz' b.inp c.txt"


def test_all_is_one_quoted_argument_per_file():
    assert payload("run {all}", "a b.inp", "c.xyz").strip() == "run 'a b.inp' c.xyz"
    assert payload("run {all}", "a b.inp", "c.xyz", windows=True) == "run 'a b.inp' c.xyz"


@pytest.mark.parametrize("command", ["run x{all}", "run {all}.out", "run {all}{1}"])
def test_all_glued_to_text_is_refused(command):
    with pytest.raises(ValueError, match="word of its own"):
        build_wrapper(spec(command, "a.inp", "b.inp"), "/job/work")


@pytest.mark.parametrize("command", ["run {3}", "run {0}", "run {1} {2} {5}"])
def test_numbers_beyond_the_list_are_refused(command):
    with pytest.raises(ValueError, match="numbered from"):
        build_wrapper(spec(command, "a.inp", "b.inp"), "/job/work")


def test_shell_parameters_and_brackets_are_left_alone():
    line = payload("run {1} ${1} ${2} x[1] [2]", "a.inp", "b.inp")
    assert line.strip() == "run a.inp ${1} ${2} x[1] [2]"


def test_numbered_files_are_refused_at_submission(client, alice):
    data = b"x"
    file = {"path": "a.inp", "size": 1, "sha256": hashlib.sha256(data).hexdigest()}
    response = reserve(client, alice, command="run {1} {2}", files=[file])
    assert response.status_code == 400
    assert "{2}" in response.json()["message"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX cat and redirection")
def test_job_reads_its_files_in_list_order(client, alice):
    files = {"z.inp": b"first\n", "sub/a.inp": b"second\n", "m.inp": b"third\n"}
    response = reserve(
        client,
        alice,
        command="cat {1} {2} {3} > ordered.out; printf '%s\\n' {all} > names.out",
        files=[
            {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in files.items()
        ],
    )
    assert response.status_code == 201, response.text
    job = response.json()["id"]
    for name, data in files.items():
        uploaded = client.put(
            f"{API}/jobs/{job}/files/{name}",
            content=data,
            headers={**alice["headers"], "Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}"},
        )
        assert uploaded.status_code == 200, uploaded.text
    assert client.post(f"{API}/jobs/{job}/commit", headers=alice["headers"]).status_code == 200
    assert wait_job(client, job, {"DONE", "FAILED", "LOST"})["state"] == "DONE"
    work = client.app.state.jobs.directory(job)
    assert (work / "ordered.out").read_text() == "first\nsecond\nthird\n"
    assert (work / "names.out").read_text().split() == list(files)


def test_bash_runs_numbered_files(tmp_path):
    shell = r"C:\Program Files\Git\bin\bash.exe" if os.name == "nt" else "/bin/bash"
    if not os.path.exists(shell):
        pytest.skip("Bash unavailable")
    (tmp_path / "one two.txt").write_text("1")
    (tmp_path / "b.txt").write_text("2")
    script, _ = build_wrapper(
        spec("cat {2} {1} > joined.out", "one two.txt", "b.txt"), tmp_path.as_posix()
    )
    path = tmp_path / "run.sh"
    path.write_text(script, encoding="utf-8", newline="\n")
    result = subprocess.run([shell, path.as_posix()], capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "joined.out").read_text() == "21"


def test_web_page_checks_the_server_reserved_names():
    import re
    from pathlib import Path
    from job_server.files import RESERVED

    source = (Path(__file__).resolve().parents[1] / "job_server/web/app.js").read_text("utf-8")
    listed = re.search(r"UPLOAD_RESERVED=new Set\(\[([^\]]*)\]\)", source).group(1)
    assert set(re.findall(r"'([^']+)'", listed)) == RESERVED
