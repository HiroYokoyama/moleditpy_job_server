import os
import sys
from pathlib import Path

DEPENDENCY_FLOORS = {
    "fastapi": "0.143.0",
    "uvicorn": "0.54.0",
    "cryptography": "50.0.2",
    "psutil": "7.2.2",
    "starlette": "1.3.1",
    "anyio": "4.14.2",
    "packaging": "25",
}


#: The PYTHONPATH this server was started with, kept for the jobs it runs.
ORIGINAL_PYTHONPATH = "MOLEDITPY_JOB_SERVER_ORIGINAL_PYTHONPATH"


def module_environment():
    """Environment for ``python -m job_server``; payload_environment undoes it."""
    environment = os.environ.copy()
    inherited = environment.get("PYTHONPATH", "")
    environment.setdefault(ORIGINAL_PYTHONPATH, inherited)
    package = str(Path(__file__).resolve().parents[1])
    environment["PYTHONPATH"] = package + (os.pathsep + inherited if inherited else "")
    return environment


def payload_environment():
    """Environment for a job: without the import path the server added for itself.

    That path is a whole site-packages folder after a pip installation, and a
    job's own Python would import the server's packages from it first.
    """
    environment = os.environ.copy()
    original = environment.pop(ORIGINAL_PYTHONPATH, None)
    if original:
        environment["PYTHONPATH"] = original
    elif original is not None:
        environment.pop("PYTHONPATH", None)
    return environment


def outdated_dependencies():
    """{package: installed version, or None} of those below the version the server needs."""
    from importlib.metadata import PackageNotFoundError, version
    from packaging.version import Version

    outdated = {}
    for package, minimum in DEPENDENCY_FLOORS.items():
        try:
            installed = version(package)
        except PackageNotFoundError:
            installed = None
        if installed is None or Version(installed) < Version(minimum):
            outdated[package] = installed
    return outdated


def ensure_secure_dependencies():
    outdated = [f"{package}>={DEPENDENCY_FLOORS[package]}" for package in outdated_dependencies()]
    if outdated:
        raise RuntimeError(
            "Update this daemon's Python environment before starting Job Server: "
            + ", ".join(outdated)
            + ". Install the current wheel with python -m pip install --upgrade."
        )


def python_executable(settings):
    if settings.python_executable:
        path = Path(settings.python_executable).expanduser()
        if not path.is_file():
            raise ValueError("Configured python_executable is not a file")
        return str(path)
    if getattr(sys, "frozen", False):
        raise ValueError(
            "Set python_executable in settings to a Python environment with Job Server installed; the frozen MoleditPy executable cannot run Python modules"
        )
    return sys.executable
