"""Do only one transfer at a time while dCache has a queue.

A pool has a maximum number of movers: transfers that run at the same time. The rest
waits in a queue. With several transfers at once, we would take each place that
becomes free, at the expense of others, and it wouldn't make us any faster.

When a transfer doesn't start, we ask how many movers are waiting in the poolgroup of
the folder. If there are any, there is only one transfer at a time, for all folders in
that poolgroup together. When none are waiting any more, it becomes 2, then 4, and so
on, one step per minute. Nothing that runs or waits is broken off: it would lose its place
in the queue.

If dCache doesn't tell us about its queues, we only look at our own transfers.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING, Callable, Optional

from dcache_sync.context import inherit

if TYPE_CHECKING:
    from dcache_sync.remote import AdaRemote

logger = logging.getLogger("dcache_sync.sync")

#: Ask about the queue when a transfer hasn't started after so many seconds.
SLOW = 10
#: Without an answer, take it for a queue after so many seconds.
VERY_SLOW = 30
#: Seconds between two questions. The PoolManager itself gets new numbers from the
#: pools every 30 s.
EVERY = 60
#: An upload has started when dCache has taken more bytes than this. Less may
#: still be in the buffers of the network.
BUFFERS = 20_000_000
#: Then we may not see it, or this dCache doesn't have it. Not 503: that may pass.
REFUSED = (401, 403, 404)


class Poolgroup:
    """What we know about the queue of a poolgroup, and what we do about it."""

    def __init__(self, name: str = "") -> None:
        #: "" if we don't know which poolgroup it is.
        self.name = name
        #: Highest number of transfers at the same time. None: as in the settings.
        self.limit: Optional[int] = None
        #: Number of waiting movers. None if dCache doesn't tell.
        self.queued: Optional[int] = None
        self.asked = self.changed = float("-inf")
        #: A transfer has started since the last change.
        self.started = False


class Slot:
    """One transfer that runs, or that waits for its turn here."""

    def __init__(self, owner: Slots) -> None:
        self.owner = owner
        self.running = False
        #: Since when dCache lets us wait. None if it doesn't.
        self.since: Optional[float] = None
        #: Bytes of an upload that dCache has taken.
        self.sent = 0

    def waited(self, now: float) -> float:
        """How long the transfer hasn't started."""
        if self.since is None or self.sent > BUFFERS:
            return 0.0                       # e.g. dCache is checking a large file
        return now - self.since


class Slots:
    """The transfers of one folder. Each one is between ``enter()`` and ``leave()``, in
    one thread. The rest is about the transfer of the calling thread."""

    def __init__(self, movers: Movers, poolgroups: Callable[[], Optional[list[str]]],
                 queued: Callable[[str], Optional[int]]) -> None:
        #: To share it with other folders, replace it before the first transfer.
        self.movers = movers
        #: Ask dCache for the names of the poolgroups, and for the number of waiting movers
        #: in one. None: it doesn't tell. They raise an exception if it can't now.
        self.ask_poolgroups, self.ask_queued = poolgroups, queued
        self.groups = [Poolgroup()]
        self.ask_after = float("-inf")       # when to ask for the poolgroups
        self.refused = False
        self.most = 1
        self.inherit: Callable[[], None] = lambda: None
        self._mine: dict[int, Slot] = {}
        self._left = float("-inf")           # when the last transfer ended

    def enter(self, most: int, stop: Callable[[], bool]) -> bool:
        """Wait until there may be another transfer. False if ``stop()`` became true
        before that; call ``wake()`` when it does. ``most`` is the number of transfers at
        the same time without a queue."""
        self.most, self.inherit = most, inherit()
        slot = Slot(self)
        if not self.movers.enter(slot, stop):
            return False
        self._mine[threading.get_ident()] = slot
        return True

    def leave(self) -> None:
        self._left = self.movers.clock()
        self.movers.leave(self._mine.pop(threading.get_ident()))

    def wake(self) -> None:
        self.movers.wake()

    def request(self) -> None:
        """We send a request for a transfer."""
        slot = self._mine.get(threading.get_ident())
        if slot is not None:
            slot.sent, slot.since = 0, self.movers.clock()
            self.movers.watch()

    def sent(self, n: int) -> None:
        """dCache took this many bytes. Now we wait ourselves, for the speed limit."""
        slot = self._mine.get(threading.get_ident())
        if slot is not None:
            slot.since = None
            slot.sent += n

    def next(self) -> None:
        """We go on sending."""
        slot = self._mine.get(threading.get_ident())
        if slot is not None:
            slot.since = self.movers.clock()

    def answered(self) -> None:
        """dCache answered the request, so the transfer has started, or is ready."""
        slot = self._mine.get(threading.get_ident())
        if slot is not None:
            slot.since = None
            self.movers.started(self)

    def stalled(self) -> bool:
        """Nothing gets on: dCache lets all our transfers wait, or it's the turn of
        another folder."""
        now, mine = self.movers.clock(), list(self._mine.values())
        if mine:
            return all(slot.waited(now) >= SLOW for slot in mine)
        return self.busy()[0] is not None and now - self._left >= SLOW

    def busy(self) -> tuple[Optional[int], int]:
        """The number of transfers at a time because of a queue (None if there is no
        queue), and how many are waiting in dCache (0 if not known)."""
        limited = [(g.limit, g.queued or 0) for g in self.groups if g.limit is not None]
        if not limited:
            return None, 0
        return min(limit for limit, _ in limited), sum(queued for _, queued in limited)


class Movers:
    """The transfers of all folders in one dCache."""

    def __init__(self, tick: float = 1.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        #: Look this often; 0 is never, for tests.
        self.tick = tick
        self.clock = clock
        self._lock = threading.Condition()
        #: Running and waiting, in the order in which they came.
        self._slots: list[Slot] = []
        self._groups: dict[str, Poolgroup] = {}
        self._thread: Optional[threading.Thread] = None

    # ---- one transfer ----

    def enter(self, slot: Slot, stop: Callable[[], bool]) -> bool:
        with self._lock:
            self._slots.append(slot)
            try:
                while not stop():
                    if self._has_room(slot):
                        slot.running = True
                        # There may be room for the next one, too. If that looked before
                        # us, it saw that it wasn't its turn yet.
                        self._lock.notify_all()
                        return True
                    self._watch()            # to see when the queue is gone
                    self._lock.wait()
                return False
            finally:
                if not slot.running:
                    self._remove(slot)

    def leave(self, slot: Slot) -> None:
        with self._lock:
            self._remove(slot)

    def _remove(self, slot: Slot) -> None:
        self._slots.remove(slot)
        self._lock.notify_all()

    def wake(self) -> None:
        with self._lock:
            self._lock.notify_all()

    def _has_room(self, slot: Slot) -> bool:
        for group in slot.owner.groups:
            if group.limit is None:
                continue
            others = [s for s in self._slots if s is not slot and group in s.owner.groups]
            if sum(s.running for s in others) >= group.limit:
                return False
            # The others were first. So folders take turns.
            mine = self._slots.index(slot)
            if any(not s.running and group in s.owner.groups for s in self._slots[:mine]):
                return False
        return True

    def started(self, owner: Slots) -> None:
        for group in owner.groups:
            group.started = True

    # ---- watching ----

    def watch(self) -> None:
        with self._lock:
            self._watch()

    def _watch(self) -> None:
        if self._thread is None and self.tick:
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name="dcache-sync-movers")
            self._thread.start()

    def _run(self) -> None:
        while True:
            time.sleep(self.tick)
            with self._lock:
                if not self._slots:
                    self._thread = None
                    return
            try:
                self.look()
            except Exception:                # transfers go on without it
                logger.exception("Can't watch the queue of dCache")

    def _waited(self) -> dict[Slots, float]:
        """For each folder with transfers, how long one of them hasn't started."""
        with self._lock:
            now, result = self.clock(), {}
            for slot in self._slots:
                waited = slot.waited(now) if slot.running else 0.0
                result[slot.owner] = max(result.get(slot.owner, 0.0), waited)
            return result

    def look(self) -> None:
        """Ask dCache what we need to know, and change the limits. Not with the lock:
        an answer may take long."""
        waited = self._waited()
        limited = any(g.limit is not None for owner in waited for g in owner.groups)
        for owner, seconds in waited.items():
            if (seconds >= SLOW or limited) and self.clock() >= owner.ask_after:
                self._find_poolgroups(owner)
        members: dict[Poolgroup, list[Slots]] = {}
        for owner in waited:
            for group in owner.groups:
                members.setdefault(group, []).append(owner)
        for group, owners in members.items():
            slow = max(waited[owner] for owner in owners) >= SLOW
            new = False
            if (slow or group.limit is not None) and self.clock() - group.asked >= EVERY:
                group.asked, new = self.clock(), True
                group.queued = self._ask(group, owners)
            # It may have taken a while.
            now = self._waited()
            self._decide(group, owners, max(now.get(owner, 0.0) for owner in owners), new)

    def _find_poolgroups(self, owner: Slots) -> None:
        owner.inherit()
        try:
            names = owner.ask_poolgroups()
        except Exception as exc:
            logger.debug("Can't find the poolgroup now: %s", exc)
            owner.ask_after = self.clock() + EVERY
            return
        owner.ask_after = float("inf")
        if names:
            with self._lock:
                owner.groups = [self._groups.setdefault(name, Poolgroup(name))
                                for name in names]
                self._lock.notify_all()

    def _ask(self, group: Poolgroup, owners: list[Slots]) -> Optional[int]:
        for owner in owners:
            if not group.name or owner.refused:
                continue
            owner.inherit()
            try:
                queued = owner.ask_queued(group.name)
            except Exception as exc:
                logger.debug("Can't ask for the queue of '%s' now: %s", group.name, exc)
                return None
            if queued is not None:
                return queued
            owner.refused = True             # maybe another login may see it
        return None

    def _decide(self, group: Poolgroup, owners: list[Slots], waited: float,
                new: bool) -> None:
        if group.queued is None:             # we only know about ourselves
            if waited >= VERY_SLOW:
                self._limit(group, owners, 1)
            elif (group.limit is not None and waited < SLOW and group.started
                    and self.clock() - group.changed >= EVERY):
                self._limit(group, owners, 2 * group.limit)
        elif not new:
            return
        elif group.queued:
            self._limit(group, owners, 1)
        elif group.limit is not None and waited < SLOW:      # the numbers may be old
            self._limit(group, owners, 2 * group.limit)

    def _limit(self, group: Poolgroup, owners: list[Slots], limit: int) -> None:
        with self._lock:
            before = group.limit
            enough = limit > 1 and limit >= max(owner.most for owner in owners)
            group.limit = None if enough else limit
            group.changed, group.started = self.clock(), False
            self._lock.notify_all()
        if before is None and group.limit is not None:
            text = (f"dCache is busy ({group.queued} transfer(s) waiting in poolgroup "
                    f"'{group.name}')" if group.queued else "dCache is busy")
            text += "; transferring one file at a time."
        elif before is not None and group.limit is None:
            text = "dCache is not busy any more; transferring as usual."
        else:
            return
        for owner in owners:
            owner.inherit()
            logger.info("%s", text)


# ---- asking dCache ----

def slots(remote: AdaRemote) -> Slots:
    """For a folder in a real dCache."""
    from dcache_sync.space import optional

    def queued(name: str) -> Optional[int]:
        from ada.utils import encode_path

        answer = optional(lambda: remote.api.get(f"poolgroups/{encode_path(name)}/queues"),
                          REFUSED)
        if answer is None:
            return None
        pools = answer.get("costDataForPools")
        if not pools:
            raise LookupError("no pools in the answer")
        # Of all queues of a pool: we don't know which one the WebDAV door uses.
        return sum(pool["mover"]["queued"] for pool in pools.values())

    return Slots(Movers(), lambda: optional(
        lambda: remote.client.poolgroups_for_path(remote.root), REFUSED), queued)
