"""A log line now and then during long work, like:

    Uploaded 1,234 of 10,000 files, 45.2 of 500.0 GB (9%), 11.3 MB/s, about 11 h 10 min left
    Deleted 1,234 of 4,195 files in dCache (29%), about 1 min left
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Callable, Optional

from dcache_sync.status import ProgressInfo

logger = logging.getLogger("dcache_sync.progress")

#: The remaining time is estimated from the speed over this many reports.
WINDOW = 10
#: And for info(), over this many seconds.
INFO_WINDOW = 20.0
#: In the first minute there is a line every so many seconds, so that you soon
#: see that something happens.
FIRST_INTERVAL = 10.0
FIRST_REPORTS = 6


def format_size(n: float, unit_of: Optional[float] = None) -> str:
    """``n`` bytes as e.g. "45.2 GB", in the unit that suits ``unit_of``."""
    size = n if unit_of is None else unit_of
    for unit, factor in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6)):
        if size >= factor:
            return f"{n / factor:.1f} {unit}"
    return f"{n / 1e3:.1f} kB"


def format_time(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 1:
        return "less than a minute"
    hours, minutes = divmod(minutes, 60)
    if hours >= 48:
        return f"about {hours // 24} days {hours % 24} h"
    return f"about {hours} h {minutes} min" if hours else f"about {minutes} min"


class Progress:
    """Counts files and bytes, and logs them every ``interval`` seconds (and
    more often in the first minute). 0 means never.

    Use as a context manager. ``add`` counts bytes of the file that the
    calling thread is working on, so several files can be in progress at once.
    ``kind`` is for ``info()``; see ProgressInfo. ``things`` is for work without
    bytes, where each action has size 1: what is counted, like "folders".
    """

    def __init__(self, verb: str, interval: float, files: Optional[int] = None,
                 size: int = 0, clock: Callable[[], float] = time.monotonic,
                 kind: str = "", things: str = "") -> None:
        self.things = things
        self.kind = kind
        self.verb = verb
        self.interval = interval
        self.total_files = files          # None: not known beforehand
        self.total_size = size
        self.files = 0
        self.size = 0
        self._clock = clock
        self._busy: dict[int, list[int]] = {}   # thread -> [bytes so far, file size]
        self._lock = threading.Lock()
        self._history = deque([(clock(), 0)], maxlen=WINDOW + 1)
        self._samples = deque([(clock(), 0)])    # as _history, for info()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "Progress":
        if self.interval > 0:
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name="dcache-sync-progress")
            self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()

    def _run(self) -> None:
        for _ in range(FIRST_REPORTS):
            if self._stop.wait(min(self.interval, FIRST_INTERVAL)):
                return
            logger.info("%s", self.report())
        while not self._stop.wait(self.interval):
            logger.info("%s", self.report())

    # ---- counting ----

    def begin(self, size: int) -> None:
        with self._lock:
            self._busy[threading.get_ident()] = [0, size]

    def add(self, n: int) -> None:
        with self._lock:
            busy = self._busy.get(threading.get_ident())
            if busy is not None:
                # More than the file size is possible if data is sent again.
                busy[0] = min(busy[0] + n, busy[1])

    def end(self, ok: bool = True) -> None:
        with self._lock:
            _, size = self._busy.pop(threading.get_ident())
            if ok:
                self.files += 1
                self.size += size
            elif self.total_files is not None:  # failed or postponed: no longer to do
                self.total_files -= 1
                self.total_size -= size

    # ---- reporting ----

    def info(self) -> ProgressInfo:
        """The same as numbers. To be called about every second."""
        with self._lock:
            done = self.size + sum(n for n, _ in self._busy.values())
            files, total_files, total = self.files, self.total_files, self.total_size
            busy = len(self._busy)
            busy_left = sum(size - n for n, size in self._busy.values())
            now = self._clock()
            self._samples.append((now, done))
            while len(self._samples) > 2 and now - self._samples[0][0] > INFO_WINDOW:
                self._samples.popleft()
            first_time, first_done = self._samples[0]
        speed = max(0.0, done - first_done) / max(now - first_time, 1e-9)
        known = total_files is not None
        return ProgressInfo(
            self.kind, files, done, total_files, total if known else None, speed,
            max(0, total - done) / speed if known and speed > 0 else None,
            busy, busy_left / speed if speed > 0 else 0.0 if not busy_left else None)

    def report(self) -> str:
        with self._lock:
            done = self.size + sum(n for n, _ in self._busy.values())
            files, total_files, total = self.files, self.total_files, self.total_size
        now = self._clock()
        last_time, last_done = self._history[-1]
        self._history.append((now, done))
        first_time, first_done = self._history[0]
        speed = max(0.0, done - last_done) / max(now - last_time, 1e-9)
        average = (done - first_done) / max(now - first_time, 1e-9)

        if total_files is None:
            return f"{self.verb} {files:,} files, {format_size(done)}, {format_size(speed)}/s"
        percent = 100 * done / total if total else 100
        left = (f"{format_time((total - done) / average)} left" if average > 0
                else "remaining time unknown")
        if self.things:
            return (f"{self.verb} {files:,} of {total_files:,} {self.things} "
                    f"({percent:.0f}%), {left}")
        amount = format_size(done, total).split()[0]
        return (f"{self.verb} {files:,} of {total_files:,} files, "
                f"{amount} of {format_size(total)} ({percent:.0f}%), "
                f"{format_size(speed)}/s, {left}")
