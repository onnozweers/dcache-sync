"""Carry out a plan, carefully.

Uploads and downloads run a few at a time, in threads. Everything else
(renames, deletions, conflicts, folders) is done one by one, and never
at the same time as transfers.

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
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from itertools import groupby
from typing import Optional

from dcache_sync import checksum as cks
from dcache_sync.localfs import LocalFS, conflict_name
from dcache_sync.models import BaseRecord, Entry, Snapshot, parent_of
from dcache_sync.planner import Action, Plan, parents
from dcache_sync.progress import Progress
from dcache_sync.remote import Remote
from dcache_sync.state import State

logger = logging.getLogger("dcache_sync.sync")

#: Kinds of actions that may run at the same time as others of that kind.
PARALLEL = ("upload", "download")


class Changed(Exception):
    """A file changed between the scan and the action; retry next round."""


@dataclass
class Report:
    done: list[Action] = field(default_factory=list)
    retry: list[tuple[Action, str]] = field(default_factory=list)
    errors: list[tuple[Action, str]] = field(default_factory=list)
    #: Remote directories whose contents changed, to refresh a cached snapshot.
    touched_remote_dirs: set[str] = field(default_factory=set)


def _fatal(exc: Exception) -> bool:
    """Errors that will fail every following action too, so stop now."""
    try:
        from ada.exceptions import AdaAuthError, AdaAuthenticationError
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, (AdaAuthError, AdaAuthenticationError))


def _size(action: Action) -> int:
    """Number of bytes to transfer."""
    return (action.local if action.kind == "upload" else action.remote).size


class Executor:
    def __init__(self, local: LocalFS, remote: Remote, state: State, remote_snap: Snapshot,
                 transfers: int = 4, progress_interval: float = 0):
        self.local = local
        self.remote = remote
        self.state = state
        self.remote_dirs = {p for p, e in remote_snap.entries.items() if e.is_dir} | {""}
        self.transfers = max(1, transfers)
        self.progress_interval = progress_interval
        self._progress: Optional[Progress] = None
        self._dirs_lock = threading.Lock()
        self._stop = threading.Event()

    def run(self, plan: Plan) -> Report:
        report = Report()
        # The plan is sorted by kind, so this gives one group per kind.
        for kind, group in groupby(plan.actions, key=lambda a: a.kind):
            actions = list(group)
            if kind in PARALLEL:
                self._transfer(kind, actions, report)
            else:
                for action in actions:
                    self._attempt(action, report)
        return report

    def _transfer(self, kind: str, actions: list[Action], report: Report) -> None:
        verb = "Uploaded" if kind == "upload" else "Downloaded"
        with Progress(verb, self.progress_interval, len(actions),
                      sum(_size(a) for a in actions)) as progress:
            self._progress = progress
            self.remote.on_transfer = progress.add
            try:
                if self.transfers > 1 and len(actions) > 1:
                    self._run_parallel(actions, report)
                else:
                    for action in actions:
                        self._attempt_transfer(action, report)
            finally:
                self._progress = None
                self.remote.on_transfer = None

    def _attempt_transfer(self, action: Action, report: Report) -> None:
        self._progress.begin(_size(action))
        ok = False
        try:
            ok = self._attempt(action, report)
        finally:
            self._progress.end(ok)

    def _run_parallel(self, actions: list[Action], report: Report) -> None:
        pool = ThreadPoolExecutor(min(self.transfers, len(actions)), "dcache-sync-transfer")
        try:
            for future in as_completed([pool.submit(self._attempt_transfer, a, report)
                                        for a in actions]):
                future.result()  # raises fatal errors
        except BaseException as exc:
            self._stop.set()  # don't start any more
            if not isinstance(exc, Exception):
                # Ctrl-C: also break off what's running, which could take hours.
                logger.info("Stopping the running transfers.")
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
            if action.kind not in ("record", "drop"):
                logger.info("%s", action.describe())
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
            if _fatal(exc):
                raise
            report.errors.append((action, str(exc)))
            if self._stop.is_set():
                logger.debug("Stopped: %s: %s", action.describe(), exc)
            else:
                logger.error("Failed: %s: %s", action.describe(), exc)
        return False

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
                same = cks.same(self.local.checksums_for(a.path, needed), uploaded.checksums)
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
        except BaseException:
            try:
                self.remote.discard(tmp)
            except Exception:
                logger.warning("Could not remove temporary upload '%s' in dCache.", tmp)
            raise
        final = self.remote.stat(a.path)
        self._save(a.path, L, final)

    def _download(self, a: Action, report: Report) -> None:
        self._fetch(a.path, a.remote, expect_local=a.local)

    def _fetch(self, path: str, R: Entry, expect_local) -> None:
        # Downloading a file that is only on tape would stage it. Its disk
        # copy may have been removed since the scan, so check right before.
        if not self._check_remote(R).online:
            raise Changed("file is only on tape")
        tmp = self.local.new_tmp_path()
        try:
            self.remote.get(path, str(tmp))
            algs = tuple(dict.fromkeys(("adler32",) + tuple(a for a in cks.PREFERRED
                                                            if a in R.checksums)))
            sums = cks.compute(str(tmp), algs)
            if cks.same(sums, R.checksums) is False:
                raise RuntimeError("checksum of the downloaded file does not match dCache's")
            if expect_local is not None:
                self._check_local(expect_local)
            elif self.local.abs(path).exists():
                raise Changed(f"'{path}' was created locally during the sync")
            self.local.install(tmp, path, R.mtime)
        finally:
            if tmp.exists():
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
