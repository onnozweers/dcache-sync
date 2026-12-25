"""Waiting for dCache to come back.

Being offline is normal: a laptop on its way to the office, or a dCache that
is down for a day of maintenance. So nothing is tried file by file meanwhile;
one small request now and then finds out whether dCache is there again.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger("dcache_sync.outage")

FIRST_DELAY = 10.0
MAX_DELAY = 300.0
#: The wait is cut in slices, to notice that the computer has slept.
SLICE = 5.0


def format_duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return f"{int(seconds)} s"
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


class Outage:
    """Keeps track of one period in which syncing doesn't work.

    Args:
        is_online: Asks dCache for something small.
        max_time: Give up after this many seconds (None: never).
        stop: Set to stop waiting.
        wake: Called every few seconds; True means "try now".
    """

    def __init__(
        self,
        is_online: Callable[[], bool],
        max_time: Optional[float] = None,
        stop: Optional[threading.Event] = None,
        wake: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.time,
        sleep: Optional[Callable[[float], object]] = None,
    ) -> None:
        self.is_online = is_online
        self.max_time = max_time
        self.stop = stop or threading.Event()
        self.wake = wake
        self._clock = clock                # wall clock: it goes on during sleep
        self._sleep = sleep or self.stop.wait
        self._since: Optional[float] = None
        self._delay = FIRST_DELAY
        self._reason = ""

    @property
    def active(self) -> bool:
        return self._since is not None

    def over(self) -> bool:
        """Syncing works (again). Returns True if there was an outage."""
        if self._since is None:
            return False
        logger.warning("Syncing works again, after %s.",
                       format_duration(self._clock() - self._since))
        self._since = None
        self._delay = FIRST_DELAY
        self._reason = ""
        return True

    def wait(self, message: str, reason: str = "offline",
             delay: Optional[float] = None) -> bool:
        """Wait until it makes sense to try again. With ``delay``, just wait
        that long, without asking dCache.

        Returns False if waiting took too long, or was stopped.
        """
        if self._since is None:
            self._since = self._clock()
        elif self._too_long():
            return False  # dCache answers, but syncing still doesn't work
        if reason != self._reason:         # say it once, not at every attempt
            self._reason = reason
            limit = f" (at most {format_duration(self.max_time)})" if self.max_time else ""
            logger.warning("%s Waiting until it works again%s.", message, limit)
        while True:
            if delay is not None:
                self._pause(delay)
            else:
                # Not exactly the same for everyone: after maintenance, all
                # clients would come back at the same moment.
                self._pause(self._delay * random.uniform(0.75, 1.25))
                self._delay = min(self._delay * 2, MAX_DELAY)
            if self.stop.is_set():
                return False
            if delay is not None or self.is_online():
                return True
            if self._too_long():
                return False

    def _too_long(self) -> bool:
        return self.max_time is not None and self._clock() - self._since >= self.max_time

    def _pause(self, seconds: float) -> None:
        start = before = self._clock()
        while not self.stop.is_set():
            left = start + seconds - before
            if left <= 0:
                return
            self._sleep(min(SLICE, left))
            now = self._clock()
            slept = now - before > SLICE + 30
            before = now
            if slept or (self.wake() and now - start >= FIRST_DELAY):
                self._delay = FIRST_DELAY
                return
