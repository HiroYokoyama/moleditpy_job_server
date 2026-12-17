"""Server load, recorded whether or not anyone is watching.

The dashboard and the Web UI draw their trend lines from this, so the lines
are already there when a window opens or a user signs in. The last hour keeps
every sample; older load is kept as averages that grow coarser with age,
up to three months. It lives in memory only: a restart begins it again, and
the gap shows on the lines.
"""

import logging
from bisect import bisect_left
import threading
import time
from collections import deque

INTERVAL = 10
#: Every sample is kept this long.
FINE_SECONDS = 60 * 60
#: (seconds averaged into one row, seconds kept), finest first. Each level is
#: averaged from the one before it as its periods close.
#: A dashboard card is a few hundred pixels wide, so each span keeps well under
#: a thousand rows; each period is a whole multiple of the one before it.
TIERS = (
    (2 * 60, 24 * 60 * 60),
    (10 * 60, 7 * 24 * 60 * 60),
    (60 * 60, 30 * 24 * 60 * 60),
    (3 * 60 * 60, 90 * 24 * 60 * 60),
)
KEEP_SECONDS = TIERS[-1][1]
# Each sample: time, running, waiting, CPU in use %, memory in use %,
# CPU reserved %, memory reserved %, each GPU in use % (a list, one per GPU, in
# nvidia-smi's order; None without GPUs), GPUs reserved %.
# Arrays rather than objects keep the history small. New fields go on the end, so
# a client that knows only the first seven reads them where they always were.
FIELDS = (
    "time",
    "running",
    "pending",
    "cpu_percent",
    "memory_percent",
    "reserved_cpu_percent",
    "reserved_memory_percent",
    "gpu_percents",
    "reserved_gpu_percent",
)
_COUNTS = (1, 2)
_GPUS = 7


def share(used, total):
    try:
        return round(max(0.0, min(100.0, 100.0 * used / total)), 1)
    except (TypeError, ZeroDivisionError):
        return None


def each_gpu(usage):
    """Each GPU's utilisation, one line per GPU on the graph; None without GPUs.
    A GPU that reports no figure keeps its place as None."""
    if not usage:
        return None
    return [
        g.get("utilization_percent")
        if isinstance(g.get("utilization_percent"), (int, float))
        else None
        for g in usage
    ]


def _mean(values):
    known = [value for value in values if isinstance(value, (int, float))]
    return round(sum(known) / len(known), 1) if known else None


def average(rows):
    """One row standing for ``rows``, at the time of the last: queue counts at their
    peak, so a short burst of jobs still shows, and percentages as their mean."""
    rows = list(rows)
    gpus = [row[_GPUS] for row in rows if len(row) > _GPUS and isinstance(row[_GPUS], list)]
    count = max((len(values) for values in gpus), default=0)
    merged = [rows[-1][0]]
    for column in range(1, max(len(row) for row in rows)):
        values = [row[column] if len(row) > column else None for row in rows]
        if column in _COUNTS:
            known = [value for value in values if isinstance(value, (int, float))]
            merged.append(max(known) if known else None)
        elif column == _GPUS:
            merged.append(
                [_mean(v[i] if i < len(v) else None for v in gpus) for i in range(count)]
                if count
                else None
            )
        else:
            merged.append(_mean(values))
    return tuple(merged)


def downsample(rows, period):
    """``rows`` (oldest first) as one averaged row per whole ``period`` seconds. A
    period with a single row keeps that row as it is, so rows already thinned pass
    through untouched and only those newly come into the band are averaged."""
    merged, current, key = [], [], None
    for row in rows:
        bucket = int(row[0] // period)
        if current and bucket != key:
            merged.append(current[0] if len(current) == 1 else average(current))
            current = []
        current.append(row)
        key = bucket
    if current:
        merged.append(current[0] if len(current) == 1 else average(current))
    return merged


def thin(rows, now):
    """``rows`` with each age band reduced to its tier's period, as the server keeps
    them: what a client that has been collecting samples itself should hold."""
    rows = list(rows)
    times = [row[0] for row in rows]
    # Band edges, newest first; each band is a slice found by bisection.
    edges = [(now - FINE_SECONDS, None)] + [(now - keep, period) for period, keep in TIERS]
    result, end = [], len(rows)
    for start, period in edges:
        first = bisect_left(times, start, 0, end)
        band = rows[first:end]
        result[:0] = band if period is None else downsample(band, period)
        end = first
    return result


class _Level:
    def __init__(self, period, keep):
        self.period, self.keep = period, keep
        self.rows = deque(maxlen=keep // period + 1)
        self.open = []

    def add(self, row):
        """Take a row from the level below; the averaged row of a period that just
        closed, or None."""
        closed = None
        if self.open and int(self.open[-1][0] // self.period) != int(row[0] // self.period):
            closed = average(self.open)
            self.rows.append(closed)
            self.open = []
        self.open.append(row)
        return closed


class ResourceHistory:
    def __init__(self, resources, usage, clock=time.time):
        self.resources, self.usage, self.clock = resources, usage, clock
        self.samples = deque(maxlen=FINE_SECONDS // INTERVAL + 1)
        self.levels = [_Level(period, keep) for period, keep in TIERS]
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None

    def sample(self):
        reading = {**self.resources(), **self.usage()}
        row = (
            round(self.clock(), 1),
            reading.get("running"),
            reading.get("pending"),
            reading.get("cpu_percent"),
            reading.get("memory_percent"),
            share(reading.get("reserved_cpus"), reading.get("cpus")),
            share(reading.get("reserved_memory_mb"), reading.get("memory_mb")),
            each_gpu(reading.get("gpu_usage")),
            share(reading.get("reserved_gpus"), reading.get("gpus")),
        )
        with self.lock:
            self.samples.append(row)
            # A period is averaged once, as it closes, and handed up a level.
            passed = row
            for level in self.levels:
                passed = level.add(passed)
                if passed is None:
                    break
        return row

    def since(self, after=0.0):
        """Rows newer than ``after``, oldest first: each age band at its own detail."""
        now = self.clock()
        with self.lock:
            fine = [row for row in self.samples if row[0] >= now - FINE_SECONDS]
            rows, newest = [], [row for row in fine if row[0] > after]
            # Each level fills in only what the finer ones no longer hold.
            limit = fine[0][0] if fine else now
            resolution = []
            for level in self.levels:
                band = [
                    row
                    for row in level.rows
                    if after < row[0] < limit and row[0] >= now - level.keep
                ]
                if band:
                    rows[:0] = band
                    resolution.insert(0, [band[0][0], level.period])
                    limit = band[0][0]
        # The server's own time, so a browser on a PC whose clock differs places the samples right.
        return {
            "interval": INTERVAL,
            "keep_seconds": KEEP_SECONDS,
            "fields": FIELDS,
            "now": round(now, 1),
            # [first row time, seconds per row] for each averaged band, oldest first;
            # a client draws them with a gap wide enough not to break the line.
            "resolution": resolution,
            "samples": rows + newest,
        }

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, name="resource-history", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.sample()
            except Exception:
                logging.exception("Recording server load failed")
            self.stop_event.wait(INTERVAL)
