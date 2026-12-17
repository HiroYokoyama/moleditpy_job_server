"""NVIDIA GPUs: how many there are, how busy they are, and which ones a job gets.

GPUs are reserved by count, like cores. The count alone would let two jobs that
each ask for one GPU both land on GPU 0, so a claimed job is also given device
indices, handed to it as ``CUDA_VISIBLE_DEVICES``. Every program this server is
used for that can use a GPU at all (Gaussian, ORCA, gpu4pyscf, TeraChem) is a
CUDA program, so NVIDIA's ``nvidia-smi`` is the only reader. A PC without it
has no GPUs as far as this server is concerned, and nothing about it changes.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

#: More than any one PC carries; a typo, not a machine.
MAX_GPUS = 64

#: nvidia-smi can stall for seconds while a driver wakes a GPU; the dashboard
#: polls every few seconds and must not queue up behind it.
_TIMEOUT_SECONDS = 5
#: Each reading starts an nvidia-smi process. The load history reads every 10 s
#: and the dashboard and each browser poll every few seconds, so a reading is
#: shared for as long as the history's own interval.
_CACHE_SECONDS = 10
#: Where nvidia-smi is, or that it is absent, is looked up again this often, so
#: a driver installed later is found without a restart. Searching PATH costs
#: several milliseconds on Windows.
_LOOKUP_SECONDS = 600

_QUERY = (
    "--query-gpu=index,utilization.gpu,memory.used,memory.total,name",
    "--format=csv,noheader,nounits",
)

_lock = threading.Lock()
_cached = (0.0, None)
_located = (None, 0.0, None)  # (finder, when, path)


#: Where the driver puts nvidia-smi when it is not on PATH: current Windows
#: drivers install it in System32, older ones only in NVSMI; a service account
#: on Linux may run with a bare PATH, and WSL keeps it beside its CUDA library.
_FALLBACKS = (
    os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvidia-smi.exe"),
    os.path.join(
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        "NVIDIA Corporation",
        "NVSMI",
        "nvidia-smi.exe",
    ),
    "/usr/bin/nvidia-smi",
    "/usr/local/bin/nvidia-smi",
    "/usr/lib/wsl/lib/nvidia-smi",
)


def _nvidia_smi():
    found = shutil.which("nvidia-smi")
    if found:
        return found
    windows = os.name == "nt"
    for path in _FALLBACKS:
        if path.endswith(".exe") == windows and os.path.isfile(path):
            return path
    return None


def _program():
    """_nvidia_smi(), remembered for a while, absence included."""
    global _located
    finder, taken, path = _located
    if finder is not _nvidia_smi or time.monotonic() - taken >= _LOOKUP_SECONDS:
        _located = (_nvidia_smi, time.monotonic(), _nvidia_smi())
    return _located[2]


def _run(*arguments):
    program = _program()
    if not program:
        return ""
    try:
        result = subprocess.run(
            [program, *arguments],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECONDS,
            creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout if result.returncode == 0 else ""


def parse_readings(text):
    """``nvidia-smi --query-gpu`` CSV, as a list of dicts. Unreadable rows are skipped."""
    readings = []
    for line in (text or "").splitlines():
        fields = [field.strip() for field in line.split(",")]
        if len(fields) < 4:
            continue
        try:
            index = int(fields[0])
        except ValueError:
            continue

        def number(value):
            # "[N/A]" on GPUs that do not report a figure.
            try:
                return int(float(value))
            except ValueError:
                return None

        readings.append(
            {
                "index": index,
                "utilization_percent": number(fields[1]),
                "memory_used_mb": number(fields[2]),
                "memory_total_mb": number(fields[3]),
                "name": ",".join(fields[4:]).strip() if len(fields) > 4 else "",
            }
        )
    return readings


def readings():
    """Current use of each GPU, cached briefly. Empty without nvidia-smi."""
    global _cached
    with _lock:
        taken, value = _cached
        if value is not None and time.monotonic() - taken < _CACHE_SECONDS:
            return value
        value = parse_readings(_run(*_QUERY))
        _cached = (time.monotonic(), value)
        return value


def count():
    """How many GPUs this PC has: the "Use this PC's size" figure."""
    return min(MAX_GPUS, len(readings()))


def held(running_specs):
    """Device indices already handed to running jobs."""
    taken = set()
    for spec in running_specs:
        for index in spec.get("resources", {}).get("gpu_devices") or ():
            if isinstance(index, int):
                taken.add(index)
    return taken


def allocate(want, total, taken, forced=False):
    """Indices for a job asking for ``want`` GPUs, or None when it must wait.

    A forced job runs whatever the budget says, so when too few are free it
    shares the lowest-numbered busy ones rather than starting with fewer than
    it asked for.
    """
    if want <= 0:
        return []
    free = [index for index in range(total) if index not in taken]
    if len(free) >= want:
        return free[:want]
    if not forced:
        return None
    busy = [index for index in range(total) if index in taken]
    return (free + busy)[:want] if total else []


def environment_line(devices, windows):
    """The script line that pins a job to its devices. Empty for none."""
    if not devices:
        return ""
    value = ",".join(str(int(index)) for index in devices)
    if windows:
        return f"$env:CUDA_VISIBLE_DEVICES = '{value}'"
    return f"export CUDA_VISIBLE_DEVICES={value}"
