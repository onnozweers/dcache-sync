"""A speed limit that several threads share."""

from __future__ import annotations

import threading
import time
from typing import Callable

#: Bytes per second. With less, connections would be silent for too long.
SLOWEST = 10_000


class Limiter:
    """Call ``wait(n)`` after each ``n`` bytes. The threads get their turn in
    the order in which they ask. The limit can be changed at any moment, also
    for threads that are waiting."""

    #: Seconds. What wasn't used in this time may be caught up, because sending
    #: takes time as well; more would give a peak after each pause.
    CATCH_UP = 0.25
    #: Look this often whether the limit has changed, or we must stop.
    LOOK = 0.2

    def __init__(self, rate: float = 0) -> None:
        self._lock = threading.Lock()
        self._rate = 0.0
        self._asked = self._allowed = 0.0    # bytes since the start
        self._last = time.monotonic()
        self.set(rate)

    def set(self, rate: float) -> None:
        """Bytes per second; 0 is no limit."""
        with self._lock:
            self._update()
            self._rate = max(float(rate), SLOWEST) if rate > 0 else 0.0

    @property
    def piece(self) -> int:
        """Send at most this many bytes at once, for an even speed."""
        rate = self._rate
        return min(max(int(rate / 20), 4096), 65536) if rate else 65536

    def _update(self) -> None:
        now = time.monotonic()
        if self._rate:
            self._allowed = min(self._allowed + (now - self._last) * self._rate,
                                self._asked + self.CATCH_UP * self._rate)
        else:
            self._allowed = self._asked
        self._last = now

    def wait(self, n: int, check: Callable[[], None] = lambda: None) -> None:
        """``check`` is called now and then, and may raise an exception."""
        with self._lock:
            self._update()
            self._asked += n
            mine = self._asked
        while True:
            with self._lock:
                self._update()
                if not self._rate or self._allowed >= mine:
                    return
                left = (mine - self._allowed) / self._rate
            time.sleep(min(left, self.LOOK))
            check()


class Limits:
    """The highest speed in each direction, in kB/s; 0 is no limit. Can be
    shared by several folders."""

    def __init__(self, upload: int = 0, download: int = 0) -> None:
        self.up, self.down = Limiter(), Limiter()
        self.set(upload, download)

    def set(self, upload: int, download: int) -> None:
        """Works at once, also for running transfers."""
        self.up.set(upload * 1000)
        self.down.set(download * 1000)
