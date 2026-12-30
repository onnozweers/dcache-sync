"""A log line now and then during long work, like:

    Uploaded 1,234 of 10,000 files, 45.2 of 500.0 GB, 11.3 MB/s, 9% done, about 11 h 10 min left
    Deleted 1,234 of 4,195 files in dCache (29%), about 1 min left
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Callable, Optional

from dcache_sync.context import inherit
from dcache_sync.movers import Slots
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
#: Mention it if dCache doesn't confirm an upload within this many seconds.
CONFIRM_TIME = 5.0


class FileCost:
    """How much work a file is, apart from its bytes: checking it before and
    after, and moving it into place. Expressed in bytes, so 1,000 empty files
    can be as much work as 1 GB.

    It depends on the network and on dCache, so it's measured: this fits the
    line ``seconds = a + b * size`` through the files so far. Then a / b is
    the size that takes as long as the rest of the work for a file.
    """

    START = 1e6                              # until something is known
    LIMITS = (5e4, 2e7)
    FORGET = 0.99                            # older files count less

    def __init__(self) -> None:
        self.value = self.START
        self._n = self._x = self._y = self._xx = self._xy = 0.0

    def measured(self, size: int, seconds: float) -> None:
        def add(total: float, new: float) -> float:
            return total * self.FORGET + new
        x = size / 1e6
        self._n, self._x, self._y = add(self._n, 1), add(self._x, x), add(self._y, seconds)
        self._xx, self._xy = add(self._xx, x * x), add(self._xy, x * seconds)
        spread = self._n * self._xx - self._x ** 2
        if self._n < 5 or spread < 0.01 * self._n ** 2:
            return                           # all about the same size
        b = (self._n * self._xy - self._x * self._y) / spread
        a = (self._y - b * self._x) / self._n
        if a > 0 and b > 0:
            low, high = self.LIMITS
            self.value = min(max(a / b * 1e6, low), high)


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
        #: To show that dCache is busy.
        self.slots: Optional[Slots] = None
        self.verb = verb
        self.interval = interval
        self.total_files = files          # None: not known beforehand
        self.total_size = size
        self.files = 0
        self.size = 0
        self._clock = clock
        #: Thread -> [bytes so far, file size, start time, time of the last bytes,
        #: bytes that were there already].
        self._busy: dict[int, list] = {}
        self._cost = None if things else FileCost()
        self._fraction = 0.0
        self._lock = threading.Lock()
        # Time, bytes and files done.
        self._history = deque([(clock(), 0, 0)], maxlen=WINDOW + 1)
        self._samples = deque([(clock(), 0, 0)])    # as _history, for info()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._inherit: Callable[[], None] = lambda: None

    def __enter__(self) -> "Progress":
        if self.interval > 0:
            self._inherit = inherit()
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name="dcache-sync-progress")
            self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()

    def _run(self) -> None:
        self._inherit()
        for _ in range(FIRST_REPORTS):
            if self._stop.wait(min(self.interval, FIRST_INTERVAL)):
                return
            logger.info("%s", self.report())
        while not self._stop.wait(self.interval):
            logger.info("%s", self.report())

    # ---- counting ----

    def begin(self, size: int) -> None:
        with self._lock:
            self._busy[threading.get_ident()] = [0, size, self._clock(), self._clock(), 0]

    def add(self, n: int) -> None:
        with self._lock:
            busy = self._busy.get(threading.get_ident())
            if busy is not None:
                # More than the file size is possible if data is sent again.
                busy[0] = min(busy[0] + n, busy[1])
                busy[3] = self._clock()

    def skip(self, n: int) -> None:
        """These bytes were there already: they count, but not for the speed."""
        with self._lock:
            busy = self._busy.get(threading.get_ident())
            if busy is None:
                return
            n = min(n, busy[1] - busy[0])
            busy[0] += n
            busy[4] += n
            for history in (self._history, self._samples):
                for i, (when, size, files) in enumerate(history):
                    history[i] = when, size + n, files

    def end(self, ok: bool = True) -> None:
        with self._lock:
            _, size, start, _, skipped = self._busy.pop(threading.get_ident())
            if ok:
                if self._cost is not None:
                    self._cost.measured(size - skipped, self._clock() - start)
                self.files += 1
                self.size += size
            elif self.total_files is not None:  # failed or postponed: no longer to do
                self.total_files -= 1
                self.total_size -= size

    # ---- reporting ----

    def _work(self, size: float, files: int) -> float:
        """In bytes."""
        return size + files * (self._cost.value if self._cost is not None else 0)

    def _now(self) -> tuple[tuple[float, int, int], float]:
        """Time, bytes and files done; and the work that is left. Needs the lock."""
        done = self.size + sum(n for n, *_ in self._busy.values())
        left = 0.0
        if self.total_files is not None:
            left = max(0.0, self._work(self.total_size - done, self.total_files - self.files))
            total = self._work(self.total_size, self.total_files)
            # Never back, when the cost of a file turns out to be different.
            self._fraction = max(self._fraction, 1 - left / total if total else 1.0)
        return (self._clock(), done, self.files), left

    def _waiting(self) -> tuple[int, float]:
        """See ProgressInfo.waiting_files. Needs the lock."""
        if self.kind != "upload":
            return 0, 0.0
        now = self._clock()
        times = [now - last for n, size, _, last, _ in self._busy.values() if n >= size]
        times = [t for t in times if t >= CONFIRM_TIME]
        return len(times), max(times, default=0.0)

    def _pace(self, first: tuple[float, int, int], last: tuple[float, int, int]) -> float:
        """Work per second."""
        return max(0.0, self._work(last[1] - first[1], last[2] - first[2])
                   / max(last[0] - first[0], 1e-9))

    def _stalled(self) -> bool:
        """Then the remaining time would only grow: we don't know how long it takes."""
        return self.slots is not None and self.slots.stalled()

    def info(self) -> ProgressInfo:
        """The same as numbers. To be called about every second."""
        stalled = self._stalled()
        with self._lock:
            now, left = self._now()
            total_files, total = self.total_files, self.total_size
            busy = len(self._busy)
            waiting, waiting_seconds = self._waiting()
            busy_left = self._work(sum(size - n for n, size, *_ in self._busy.values()), busy)
            self._samples.append(now)
            while len(self._samples) > 2 and now[0] - self._samples[0][0] > INFO_WINDOW:
                self._samples.popleft()
            first = self._samples[0]
            pace, fraction = self._pace(first, now), self._fraction
        speed = max(0.0, now[1] - first[1]) / max(now[0] - first[0], 1e-9)
        known = total_files is not None
        return ProgressInfo(
            self.kind, now[2], now[1], total_files, total if known else None, speed,
            left / pace if known and pace > 0 and not stalled else None,
            busy, None if stalled else
            busy_left / pace if pace > 0 else 0.0 if not busy_left else None,
            fraction if known else None, waiting, waiting_seconds,
            *(self.slots.busy() if self.slots is not None else ()))

    def report(self) -> str:
        with self._lock:
            now, work_left = self._now()
            total_files, total = self.total_files, self.total_size
            last, first = self._history[-1], self._history[0]
            self._history.append(now)
            waiting, _ = self._waiting()
            if waiting < len(self._busy):    # the others go on
                waiting = 0
            pace, percent = self._pace(first, now), 100 * self._fraction
        _, done, files = now
        speed = max(0.0, done - last[1]) / max(now[0] - last[0], 1e-9)

        if total_files is None:
            return f"{self.verb} {files:,} files, {format_size(done)}, {format_size(speed)}/s"
        left = f"{format_time(work_left / pace)} left" if pace > 0 else "remaining time unknown"
        if self._stalled():
            left = "waiting for dCache"
        if waiting:
            left = f"waiting for dCache to confirm {waiting} file(s)"
        if self.things:
            return (f"{self.verb} {files:,} of {total_files:,} {self.things} "
                    f"({percent:.0f}%), {left}")
        amount = format_size(done, total).split()[0]
        return (f"{self.verb} {files:,} of {total_files:,} files, "
                f"{amount} of {format_size(total)}, "
                f"{format_size(speed)}/s, {percent:.0f}% done, {left}")
