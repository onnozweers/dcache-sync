"""Carry out a plan, carefully.

Uploads and downloads run a few at a time, in threads, and so do deletions
and making folders in dCache. Everything else (renames, conflicts, local
deletions) is done one by one. Different kinds of actions are never done at
the same time.

Every destructive step is preceded by a last check that the file is
still what the scan saw; if not, the action is skipped and the next
round sees the new situation. Each completed action is committed to the
state database right away.

* Uploads go to a temporary name in the same dCache directory, are
  checked against the local checksum, and are only then moved into
  place. Replacing a file means: delete the old one, move the new one in
  (dCache files can't be overwritten). The old one is only deleted if its
  PNFS ID is still the one we expect.
* Downloads go to ``.dcache-sync/tmp``, are checked against dCache's
  checksum and are moved into place atomically.
* Local deletions go to ``.dcache-sync/trash``, so they can be undone.
"""

from __future__ import annotations

import logging
import os
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from itertools import groupby
from typing import Callable, Optional

from dcache_sync import checksum as cks
from dcache_sync.context import inherit
from dcache_sync.errors import Kind, ServerUnavailable, Stopped, StorageFull, classify
from dcache_sync.localfs import LocalFS, conflict_name
from dcache_sync.models import BaseRecord, Entry, Snapshot, parent_of
from dcache_sync.movers import Slots
from dcache_sync.planner import Action, Plan, parents
from dcache_sync.progress import Progress, format_size
from dcache_sync.progress import logger as progress_logger
from dcache_sync.remote import Remote
from dcache_sync.state import State
from dcache_sync.status import Activity

logger = logging.getLogger("dcache_sync.sync")

#: Kinds of actions that may run at the same time as others of that kind.
PARALLEL = ("upload", "download")
#: And these with as many at a time as other requests to the dCache API.
PARALLEL_IN_DCACHE = ("mkdir_remote", "delete_remote", "rmdir_remote")

#: Try what failed again after these numbers of seconds. Other files go first.
RETRY_DELAYS = (10, 60, 300)
#: After this many failures without any success, assume that it's not about
#: the files, although dCache does answer (e.g. its WebDAV door is down).
MAX_FAILURES = 10


class Changed(Exception):
    """A file changed between the scan and the action; retry next round."""


@dataclass
class Report:
    done: list[Action] = field(default_factory=list)
    retry: list[tuple[Action, str]] = field(default_factory=list)
    errors: list[tuple[Action, str]] = field(default_factory=list)
    #: Remote directories whose contents changed, to refresh a cached snapshot.
    touched_remote_dirs: set[str] = field(default_factory=set)


#: For the messages about each kind of action: during, after, and what.
WORDS = {
    "upload": ("Uploading", "Uploaded", "files"),
    "download": ("Downloading", "Downloaded", "files"),
    "mkdir_remote": ("Making", "Made", "folders in dCache"),
    "mkdir_local": ("Making", "Made", "local folders"),
    "move_remote": ("Renaming", "Renamed", "files in dCache"),
    "move_local": ("Renaming", "Renamed", "local files"),
    "conflict": ("Keeping both versions of", "Kept both versions of", "files"),
    "delete_remote": ("Deleting", "Deleted", "files in dCache"),
    "delete_local": ("Deleting", "Deleted", "local files"),
    "rmdir_remote": ("Removing", "Removed", "folders in dCache"),
    "rmdir_local": ("Removing", "Removed", "local folders"),
}
#: Announce work of at least this many actions, or this many bytes to transfer.
MANY = 20
MUCH = 100_000_000
#: Files up to this many bytes are small; see Config.small_transfers.
SMALL = 1_000_000


class Lane:
    """Actions of which at most ``limit`` run at the same time."""

    def __init__(self, actions: list[Action], limit: int) -> None:
        self.todo = deque(actions)
        self.limit = limit
        self.running = 0


def _depth(action: Action) -> int:
    return action.path.count("/")


def _size(action: Action) -> int:
    """Number of bytes to transfer."""
    return (action.local if action.kind == "upload" else action.remote).size


class Executor:
    def __init__(self, local: LocalFS, remote: Remote, state: State, remote_snap: Snapshot,
                 transfers: int = 4, small_transfers: int = 8, progress_interval: float = 0,
                 retry_delays: Optional[tuple[float, ...]] = None,
                 on_activity: Callable[[Activity], None] = lambda activity: None):
        self.local = local
        self.remote = remote
        self.state = state
        self.remote_dirs = {p for p, e in remote_snap.entries.items() if e.is_dir} | {""}
        self.transfers = max(1, transfers)
        self.small_transfers = max(1, small_transfers)
        self.progress_interval = progress_interval
        #: Called for each change, in the thread that carried it out.
        self.on_activity = on_activity
        self.retry_delays = RETRY_DELAYS if retry_delays is None else retry_delays
        #: Of the current kind of action.
        self.progress: Optional[Progress] = None
        self._cancelled = threading.Event()
        self._dirs_lock = threading.Lock()
        self._stop = threading.Event()
        #: Of the workers. Notify it when ``_stop`` or ``_hold`` changes.
        self._turn = threading.Condition()     # with an RLock
        self._running = 0                    # transfers, not other actions
        self._transferring = False
        #: Start no new transfers, and stop when the running ones are finished.
        self._hold = False
        self._failed: list[tuple[Action, Exception]] = []   # to try again
        self._in_a_row = 0
        #: Also valid, but incomplete, if run() raises an exception.
        self.report = Report()

    def run(self, plan: Plan) -> Report:
        """Carry out the plan.

        Raises ServerUnavailable or StorageFull, or an error about the
        credentials, if it makes no sense to go on with other files; or
        Stopped after cancel().
        """
        report = self.report
        self.remote.allow_transfers()
        # The plan is sorted by kind, so this gives one group per kind.
        for kind, group in groupby(plan.actions, key=lambda a: a.kind):
            todo = list(group)
            for delay in (0, *self.retry_delays):
                if delay:
                    logger.info("Trying %d action(s) again in %d s.", len(todo), delay)
                    self._stop.wait(delay)
                if self._cancelled.is_set():
                    raise Stopped()
                self._failed, self._in_a_row = [], 0
                self._first_try = not delay
                if not delay:
                    self._announce(kind, todo)
                if kind in PARALLEL:
                    self._transfer(kind, todo, report)
                else:
                    self._carry_out(kind, todo, report)
                if self._cancelled.is_set():
                    raise Stopped()
                todo = [action for action, _ in self._failed]
                if not todo:
                    break
            for action, exc in self._failed:
                self._give_up(action, exc, report)
        return report

    def cancel(self, finish: bool = False) -> None:
        """Stop as soon as possible: break off transfers too, unless
        ``finish``: then only start no new ones. May be called from another
        thread, also a second time; returns at once."""
        with self._turn:
            if finish and self._transferring and self._running and not self._stop.is_set():
                self._hold = True            # resume() is still possible
                self._wake()
                return
            self._cancelled.set()
        self._halt()
        if not finish:
            self.remote.abort_transfers()

    def resume(self, before: Callable[[], None] = lambda: None) -> bool:
        """Go on after ``cancel(finish=True)``, if the running transfers are not
        finished yet. Then ``before`` is called first."""
        with self._turn:
            if not self._hold or self._stop.is_set():
                return False
            before()
            self._hold = False
            self._turn.notify_all()
            return True

    def _halt(self) -> None:
        """Start nothing new."""
        with self._turn:
            self._stop.set()
            self._turn.notify_all()
        self._wake()

    def _wake(self) -> None:
        """Workers that wait because dCache is busy must look what has changed."""
        if self.remote.slots is not None:
            self.remote.slots.wake()

    def _give_up(self, action: Action, exc: Exception, report: Report) -> None:
        report.errors.append((action, str(exc) or type(exc).__name__))
        logger.error("Failed: %s: %s", action.describe(), report.errors[-1][1])

    def _announce(self, kind: str, actions: list[Action]) -> None:
        if self.progress_interval <= 0 or kind not in WORDS:
            return
        size = sum(_size(a) for a in actions) if kind in PARALLEL else 0
        if len(actions) >= MANY or size >= MUCH:
            verb, _, things = WORDS[kind]
            progress_logger.info("%s %s %s%s.", verb, f"{len(actions):,}", things,
                                 f", {format_size(size)}" if size else "")

    def _carry_out(self, kind: str, actions: list[Action], report: Report) -> None:
        """All actions that aren't transfers. For the progress, each counts
        as 1 byte.

        In dCache, files are deleted several at a time, and so are folders
        made and removed. Those go one level after the other, because a folder
        can only be made in one that exists, and only be removed when empty."""
        _, verb, things = WORDS.get(kind, ("", "", ""))
        with Progress(verb, self.progress_interval if verb else 0, len(actions),
                      len(actions), kind=kind, things=things) as progress:
            self.progress = progress
            try:
                workers = self.remote.concurrency if kind in PARALLEL_IN_DCACHE else 1
                if kind in ("mkdir_remote", "rmdir_remote"):
                    ordered = sorted(actions, key=_depth, reverse=kind == "rmdir_remote")
                    levels = [list(level) for _, level in groupby(ordered, key=_depth)]
                else:
                    levels = [actions]
                for level in levels:
                    # A conflict includes an upload and a download.
                    self._run_parallel([Lane(level, workers)], report, lambda action: 1,
                                       self.remote.slots if kind == "conflict" else None)
            finally:
                self.progress = None

    def _transfer(self, kind: str, actions: list[Action], report: Report) -> None:
        with Progress(WORDS[kind][1], self.progress_interval, len(actions),
                      sum(_size(a) for a in actions), kind=kind) as progress:
            progress.slots = self.remote.slots
            self.progress = progress
            self.remote.on_transfer, self.remote.on_resume = progress.add, progress.skip
            self._transferring = True
            try:
                large = [a for a in actions if _size(a) > SMALL]
                small = [a for a in actions if _size(a) <= SMALL]
                self._run_parallel([Lane(large, self.transfers),
                                    Lane(small, self.small_transfers)], report, _size,
                                   self.remote.slots)
            finally:
                self._transferring = False
                self.progress = None
                self.remote.on_transfer = self.remote.on_resume = None

    def _attempt_counted(self, action: Action, report: Report, size: int) -> None:
        self.progress.begin(size)
        ok = False
        try:
            ok = self._attempt(action, report)
        finally:
            self.progress.end(ok)

    def _run_parallel(self, lanes: list[Lane], report: Report,
                      size: Callable[[Action], int], slots: Optional[Slots] = None) -> None:
        """Carry out the actions of all lanes. In total, no more run at the
        same time than the highest limit. The first lanes go first. With ``slots``,
        it can be less while dCache is busy."""
        most = max(self.transfers, self.small_transfers)

        def free_lane() -> Optional[Lane]:
            return next((x for x in lanes if x.todo and x.running < x.limit), None)

        def stop_waiting() -> bool:
            return self._stop.is_set() or self._hold or not any(x.todo for x in lanes)

        def work() -> None:
            lane = None
            while True:
                with self._turn:
                    if lane is not None:
                        lane.running -= 1
                        self._running -= 1
                        lane = None
                    while self._hold and not self._stop.is_set():
                        if not self._running:        # this was the last one
                            self._cancelled.set()
                            self._halt()
                            break
                        self._turn.wait()
                    if self._stop.is_set():
                        return
                    if free_lane() is None:
                        return               # the others can do the rest
                if slots is not None and not slots.enter(most, stop_waiting):
                    continue
                try:
                    with self._turn:
                        # It may have taken a while.
                        lane = None if stop_waiting() else free_lane()
                        if lane is None:
                            continue
                        lane.running += 1
                        self._running += 1
                        action = lane.todo.popleft()
                    if slots is not None and not any(x.todo for x in lanes):
                        slots.wake()         # the others don't have to wait any more
                    self._attempt_counted(action, report, size(action))
                finally:
                    if slots is not None:
                        slots.leave()

        workers = min(max(x.limit for x in lanes),
                      sum(min(x.limit, len(x.todo)) for x in lanes))
        if workers <= 1:
            work()
            return
        pool = ThreadPoolExecutor(workers, "dcache-sync-transfer", initializer=inherit())
        try:
            for future in as_completed([pool.submit(work) for _ in range(workers)]):
                future.result()  # raises fatal errors
        except BaseException as exc:
            self._halt()  # don't start any more
            if not isinstance(exc, Exception):
                # Ctrl-C: also break off what's running, which could take hours.
                logger.info("Stopping.")
                self.remote.abort_transfers()
            raise
        finally:
            # Wait, so that each transfer can remove its temporary file.
            pool.shutdown(wait=True, cancel_futures=True)

    def _attempt(self, action: Action, report: Report) -> bool:
        """Carry out one action and add the result to the report. Returns
        whether it was done. May run in several threads: they only append to
        the report's lists and sets."""
        if self._stop.is_set():
            return False
        try:
            getattr(self, f"_{action.kind}")(action, report)
            report.done.append(action)
            self._in_a_row = 0
            if action.kind not in ("record", "drop"):
                logger.info("%s", action.describe())
                if action.kind != "conflict":        # told already
                    self.on_activity(Activity(
                        action.kind, action.path, action.source,
                        _size(action) if action.kind in PARALLEL else None))
            return True
        except Changed as exc:
            report.retry.append((action, str(exc)))
            # Look again before the next round: the cached remote view
            # may be what's out of date.
            report.touched_remote_dirs.add(parent_of(action.path))
            if action.source:
                report.touched_remote_dirs.add(parent_of(action.source))
            logger.info("Postponed %s: %s", action.path, exc)
        except Exception as exc:
            try:
                self._handle(action, exc, report)
            except Exception:
                self._halt()  # at once, so that other threads start nothing new
                raise
        return False

    def _handle(self, action: Action, exc: Exception, report: Report) -> None:
        """Decide what to do about an error. Raises if the round must stop."""
        if self._stop.is_set():
            logger.debug("Stopped: %s: %s", action.describe(), exc)
            if classify(exc) is Kind.OFFLINE and not self.remote.is_online():
                self.remote.abort_transfers()  # the others can't finish either
            return
        text = str(exc) or type(exc).__name__
        kind = classify(exc)
        if kind is Kind.OFFLINE and self.remote.is_online():
            kind = Kind.TEMPORARY  # only this transfer broke
        if kind is Kind.OFFLINE:
            if self._hold:
                self.remote.abort_transfers()  # the others can't finish either
            raise ServerUnavailable(text) from exc
        if kind is Kind.FULL:
            raise StorageFull(f"No space left for '{action.path}': {text}") from exc
        if kind is Kind.AUTH:
            raise exc
        if kind is Kind.TEMPORARY:
            logger.info("Failed for now: %s: %s", action.describe(), text)
            self._failed.append((action, exc))
            self._in_a_row += 1
            if self._first_try and self._in_a_row >= MAX_FAILURES:
                raise ServerUnavailable(f"everything fails, the last error is: {text}") from exc
        else:
            self._give_up(action, exc, report)

    # ---- helpers ----

    def _ensure_remote_parents(self, path: str, report: Report) -> None:
        with self._dirs_lock:  # two uploads may need the same new folder
            for d in reversed(parents(path)):
                if d not in self.remote_dirs:
                    self.remote.mkdir(d)
                    self.remote_dirs.add(d)
                    self.state.put(BaseRecord(d, True))
                    report.touched_remote_dirs.add(parent_of(d))

    def _check_local(self, entry: Entry) -> None:
        if not self.local.unchanged_since_scan(entry):
            raise Changed(f"'{entry.path}' changed locally during the sync")

    def _check_remote(self, entry: Entry) -> Entry:
        current = self.remote.stat(entry.path)
        if current is None or current.fileid != entry.fileid:
            raise Changed(f"'{entry.path}' changed in dCache during the sync")
        return current

    def _save(self, path: str, local: Entry, remote: Entry) -> None:
        self.state.put(BaseRecord(
            path, False, local.size, cks.best(local.checksums), remote.fileid, local.mtime_ns,
        ))

    # ---- transfers ----

    def _upload(self, a: Action, report: Report) -> None:
        L = a.local
        self._check_local(L)
        self._ensure_remote_parents(a.path, report)
        tmp = self.remote.put_atomic(str(self.local.abs(a.path)), a.path)
        report.touched_remote_dirs.add(parent_of(a.path))
        try:
            self._check_local(L)  # not modified while uploading
            uploaded = self.remote.stat(tmp)
            if uploaded is None:
                raise RuntimeError("the uploaded file disappeared")
            same = cks.same(L.checksums, uploaded.checksums)
            if same is None and uploaded.checksums:
                needed = tuple(x for x in cks.PREFERRED if x in uploaded.checksums)
                # Not local.checksums_for(): this upload may still be finished
                # after cancel().
                same = cks.same(cks.compute(str(self.local.abs(a.path)), needed),
                                uploaded.checksums)
            if same is False or uploaded.size != L.size:
                raise RuntimeError("checksum of the uploaded file does not match; not used")
            if same is None:
                logger.warning("dCache has no checksum for '%s' yet; upload not verified.",
                               a.path)
            current = self.remote.stat(a.path)
            if current is not None:
                expected = a.remote.fileid if a.remote else None
                if expected is None or current.fileid != expected:
                    raise Changed(f"'{a.path}' changed in dCache during the sync")
                self.remote.delete(a.path)
            self.remote.move(tmp, a.path)
            self.remote.uploads.discard(tmp)
        except BaseException:
            self.remote.clean_up(tmp)
            raise
        final = self.remote.stat(a.path)
        self._save(a.path, L, final)

    def _download(self, a: Action, report: Report) -> None:
        self._fetch(a.path, a.remote, expect_local=a.local)

    def _fetch(self, path: str, R: Entry, expect_local) -> None:
        # Downloading a file that is only on tape would stage it. Its disk
        # copy may have been removed since the scan, so check right before.
        current = self._check_remote(R)
        if not current.online:
            raise Changed("file is temporarily not available" if current.unavailable
                          else "file is only on tape")
        tmp = self.local.tmp_path(R)
        # Go on with it next time. Not if it is wrong, or if the disk is full.
        keep = self.local.part_name(R) is not None
        try:
            have = tmp.stat().st_size if tmp.exists() else 0
            if have > R.size:
                tmp.unlink()
                have = 0
            if have:
                logger.info("Continuing the download of '%s': %s of %s is here already.",
                            path, format_size(have, R.size).split()[0], format_size(R.size))
            if have < R.size or not have:
                self.remote.get(path, str(tmp))
            algs = tuple(dict.fromkeys(("adler32",) + tuple(a for a in cks.PREFERRED
                                                            if a in R.checksums)))
            sums = cks.compute(str(tmp), algs)
            if cks.same(sums, R.checksums) is False:
                keep = False
                raise RuntimeError("checksum of the downloaded file does not match dCache's")
            if expect_local is not None:
                self._check_local(expect_local)
            elif self.local.abs(path).exists():
                raise Changed(f"'{path}' was created locally during the sync")
            self.local.install(tmp, path, R.mtime)
        except Exception as exc:
            if classify(exc) is Kind.FULL or getattr(exc, "status_code", 0) == 416:
                keep = False                 # 416: dCache doesn't have such a part
            raise
        finally:
            if not keep and tmp.exists():
                tmp.unlink()
        entry = self.local.stat_entry(path, sums)
        self.state.cache_checksums(path, entry.size, entry.mtime_ns, entry.fileid, sums)
        self._save(path, entry, R)

    def _conflict(self, a: Action, report: Report) -> None:
        """Keep both versions: the local one gets a conflict name."""
        self._check_local(a.local)
        online = self._check_remote(a.remote).online
        new_name = conflict_name(a.path)
        self.local.move(a.path, new_name)
        self.state.drop(a.path)
        logger.warning("Conflict on '%s': local version kept as '%s'.", a.path, new_name)
        # Now, because if the rest fails, it's no longer a conflict next time.
        self.on_activity(Activity("conflict", a.path, new_name))
        if online:
            self._fetch(a.path, a.remote, expect_local=None)
        moved = self.local.stat_entry(new_name, a.local.checksums)
        self.state.cache_checksums(new_name, moved.size, moved.mtime_ns, moved.fileid,
                                   a.local.checksums)
        self._upload(Action("upload", new_name, moved), report)

    def _record(self, a: Action, report: Report) -> None:
        if a.local.is_dir:
            self.state.put(BaseRecord(a.path, True))
        else:
            self._save(a.path, a.local, a.remote)

    # ---- simple actions ----

    def _move_remote(self, a: Action, report: Report) -> None:
        self._check_remote(a.remote)
        self._check_local(a.local)
        self._ensure_remote_parents(a.path, report)
        self.remote.move(a.source, a.path)
        report.touched_remote_dirs.update({parent_of(a.source), parent_of(a.path)})
        self.state.move(a.source, a.path)
        self._save(a.path, a.local, a.remote)

    def _move_local(self, a: Action, report: Report) -> None:
        self._check_local(a.local)
        self.local.move(a.source, a.path)
        self.state.move(a.source, a.path)
        entry = self.local.stat_entry(a.path, a.local.checksums)
        self.state.cache_checksums(a.path, entry.size, entry.mtime_ns, entry.fileid,
                                   a.local.checksums)
        self._save(a.path, entry, a.remote)

    def _delete_remote(self, a: Action, report: Report) -> None:
        self._check_remote(a.remote)
        self.remote.delete(a.path)
        report.touched_remote_dirs.add(parent_of(a.path))
        self.state.drop(a.path)

    def _delete_local(self, a: Action, report: Report) -> None:
        self._check_local(a.local)
        # Ask dCache itself: our view of it may be incomplete.
        if self.remote.stat(a.path) is not None:
            raise Changed(f"'{a.path}' is still in dCache")
        self.local.to_trash(a.path)
        self.state.drop(a.path)

    def _mkdir_remote(self, a: Action, report: Report) -> None:
        self._ensure_remote_parents(a.path, report)
        if a.path not in self.remote_dirs:
            self.remote.mkdir(a.path)
            self.remote_dirs.add(a.path)
            report.touched_remote_dirs.add(parent_of(a.path))
        self.state.put(BaseRecord(a.path, True))

    def _mkdir_local(self, a: Action, report: Report) -> None:
        self.local.mkdir(a.path)
        self.state.put(BaseRecord(a.path, True))

    def _rmdir_remote(self, a: Action, report: Report) -> None:
        if self.remote.list_dir(a.path):
            raise Changed(f"dCache folder '{a.path}' is not empty; keeping it")
        self.remote.delete(a.path, is_dir=True)
        self.remote_dirs.discard(a.path)
        report.touched_remote_dirs.add(parent_of(a.path))
        self.state.drop(a.path)

    def _rmdir_local(self, a: Action, report: Report) -> None:
        folder = self.local.abs(a.path)
        if folder.is_dir():
            leftovers = os.listdir(folder)
            rels = [f"{a.path}/{n}" for n in leftovers]
            if leftovers and all(self.local.ignore(r) for r in rels):
                for r in rels:  # only ignored clutter like .DS_Store left
                    self.local.to_trash(r)
            if not self.local.rmdir(a.path):
                raise Changed(f"local folder '{a.path}' is not empty; keeping it")
        self.state.drop(a.path)

    def _drop(self, a: Action, report: Report) -> None:
        self.state.drop(a.path)
