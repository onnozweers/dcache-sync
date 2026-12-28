"""One sync round: scan both sides, plan, check the safety limits, execute."""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from dcache_sync.config import META_DIR, OWN_FILES, Config
from dcache_sync.errors import Kind, ServerUnavailable, Stopped, classify
from dcache_sync.executor import Executor, Report
from dcache_sync.localfs import CASE_INSENSITIVE, Ignore, LocalFS, name_problem
from dcache_sync.models import Snapshot
from dcache_sync.outage import Outage
from dcache_sync.planner import DELETES, Plan, Skip, plan
from dcache_sync.remote import Remote
from dcache_sync.state import State, Uploads
from dcache_sync.status import Activity, MassDelete, Phase, ProgressInfo

logger = logging.getLogger("dcache_sync.sync")

#: Number of skipped files to name in one log line.
MAX_EXAMPLES = 3


class MassDeleteError(Exception):
    """A round would delete more than the configured limits allow."""

    def __init__(self, plan: Plan, total: int, limit_text: str) -> None:
        self.plan = plan
        self.total = total
        remote = len(plan.of("delete_remote"))
        local = len(plan.of("delete_local"))
        super().__init__(
            f"This sync would delete {remote} file(s) in dCache and {local} locally, "
            f"out of {total} synced files ({limit_text}). Nothing was changed.\n"
            "If this is what you want, run once with: dcache-sync sync --allow-mass-delete\n"
            "To see what would happen first: dcache-sync status"
        )

    @property
    def question(self) -> MassDelete:
        def paths(*kinds: str) -> tuple[str, ...]:
            return tuple(sorted(a.path for a in self.plan.of(*kinds)))
        return MassDelete(paths("delete_remote"), paths("delete_local"), self.total,
                          paths("rmdir_remote", "rmdir_local"))


@dataclass
class RoundResult:
    plan: Plan
    report: Optional[Report]


@contextmanager
def _asking_dcache() -> Iterator[None]:
    """Turn errors that mean "try again later" into ServerUnavailable."""
    try:
        yield
    except Exception as exc:
        if classify(exc) in (Kind.OFFLINE, Kind.TEMPORARY):
            raise ServerUnavailable(str(exc) or type(exc).__name__) from exc
        raise


class Syncer:
    def __init__(self, root: Path, config: Config, remote: Remote,
                 state: Optional[State] = None) -> None:
        self.root = root
        self.config = config
        self.ignore = Ignore([*OWN_FILES, *config.ignore])
        self.local = LocalFS(root, self.ignore, settle_time=config.settle_time,
                             progress_interval=config.progress_interval)
        self.remote = remote
        self.remote.ignore = self.ignore
        self.state = state or State(root / META_DIR / "state.db")
        self.remote.uploads = Uploads(self.state)
        self.remote_snap: Optional[Snapshot] = None
        #: When to try failed actions again within a round (None: the default).
        self.retry_delays: Optional[tuple[float, ...]] = None
        #: Set by cancel(), to break off a round. Clear it before the next one.
        self.cancelled = threading.Event()
        self.local.cancelled = self.remote.cancelled = self.cancelled
        self._executor: Optional[Executor] = None
        #: Called at the start of each part of a round: SCANNING or SYNCING.
        self.on_phase: Callable[[Phase], None] = lambda phase: None
        #: Called for each change that was carried out, from several threads.
        self.on_activity: Callable[[Activity], None] = lambda activity: None
        #: Deletions, as (kind, path), that the user agreed to: these don't
        #: count for the limits.
        self.approved: frozenset[tuple[str, str]] = frozenset()
        #: Number of changes synced so far, in all rounds.
        self.changes = 0
        self._reported: dict[str, str] = {}  # skipped path -> reason, as last logged

    # ---- for another thread ----

    def cancel(self, finish: bool = False) -> None:
        """Break off the running round, which then raises Stopped. With
        ``finish``, the files that are being transferred are finished first.
        Returns at once. (A request that dCache doesn't answer is not broken
        off.)"""
        self.cancelled.set()
        executor = self._executor
        if executor is not None:
            executor.cancel(finish)

    def resume(self) -> bool:
        """Go on after ``cancel(finish=True)``, if the round is still running.
        Otherwise, clear ``cancelled`` and start another round."""
        executor = self._executor
        return executor is not None and executor.resume(self.cancelled.clear)

    @property
    def progress(self) -> Optional[ProgressInfo]:
        """How far the current part of the round is, if there is one."""
        executor = self._executor
        progress = self.local.progress or (executor.progress if executor else None)
        return progress.info() if progress else None

    # ---- remote snapshot cache (for watch mode) ----

    def scan_remote(self) -> Snapshot:
        self.remote_snap = self.remote.scan()
        return self.remote_snap

    def refresh_remote(self, dirs: Iterable[str]) -> None:
        if self.remote_snap is None:
            self.scan_remote()
        else:
            with _asking_dcache():
                self.remote.refresh(self.remote_snap, dirs)

    # ---- one round ----

    def make_plan(self, full_remote_scan: bool = True) -> tuple[Plan, Snapshot]:
        local_snap = self.local.scan(self.state)
        if full_remote_scan or self.remote_snap is None:
            self.scan_remote()
        base = self.state.base()
        p = plan(
            local_snap, self.remote_snap, base,
            local_digest=self.local.checksums_for,
            case_insensitive=CASE_INSENSITIVE,
            name_problem=name_problem,
        )
        p.recent = sorted(
            path for path in local_snap.recent
            if path not in base or path not in local_snap.entries
            or base[path].local_mtime_ns != local_snap.entries[path].mtime_ns)
        return p, local_snap

    def check_limits(self, p: Plan) -> None:
        if all((a.kind, a.path) in self.approved for a in p.of(*DELETES)):
            return
        deletes = p.deletes
        total = self.state.count()
        if deletes > self.config.max_deletes:
            raise MassDeleteError(p, total, f"limit is {self.config.max_deletes} per round")
        if total >= 20 and deletes > self.config.max_delete_fraction * total:
            raise MassDeleteError(
                p, total, f"limit is {self.config.max_delete_fraction:.0%} of all files")

    def round(self, dry_run: bool = False, allow_mass_delete: bool = False,
              full_remote_scan: bool = True) -> RoundResult:
        """Scan, plan and carry out. Raises ServerUnavailable if dCache can't
        be reached (any more); the next round continues with what's left."""
        with _asking_dcache():
            return self._round(dry_run, allow_mass_delete, full_remote_scan)

    def renew_login(self, exc: Exception) -> bool:
        """Whether ``exc`` means that dCache refused us, and there are new
        credentials to try."""
        if classify(exc) is not Kind.AUTH or self.cancelled.is_set():
            return False
        try:
            renewed = self.remote.renew_login()
        except Exception as problem:
            logger.warning("Can't get a new token: %s", problem)
            return False
        if renewed:
            logger.info("dCache refused the token; trying again with a new one.")
        return renewed

    def run_until_done(self, outage: Outage, allow_mass_delete: bool = False) -> RoundResult:
        """One complete round. If dCache goes away, wait for it and go on, for
        as long as ``outage`` allows. Everything is scanned again then,
        because anything may have changed meanwhile."""
        renewed = False
        while True:
            before = self.changes
            try:
                result = self.round(allow_mass_delete=allow_mass_delete)
                outage.over()
                return result
            except ServerUnavailable as exc:
                if self.changes > before:
                    outage.over()
                if not outage.wait(f"dCache is not available ({exc})."):
                    raise
            except Exception as exc:
                if renewed and self.changes == before or not self.renew_login(exc):
                    raise
                renewed = True

    def _round(self, dry_run: bool, allow_mass_delete: bool,
               full_remote_scan: bool) -> RoundResult:
        self.on_phase(Phase.SCANNING)
        self.remote.check_auth()
        p, _ = self.make_plan(full_remote_scan=full_remote_scan)
        if dry_run:
            return RoundResult(p, None)
        # Nothing is being transferred now, so these are from a transfer that
        # couldn't clean up: dCache went away, or we were killed.
        for tmp in self.remote.uploads:
            self.remote.clean_up(tmp)
        self.local.clear_tmp(a.remote for a in p.of("download", "conflict"))
        self._report_skipped(p.skipped)
        if not allow_mass_delete:
            self.check_limits(p)
        executor = Executor(self.local, self.remote, self.state, self.remote_snap,
                            transfers=self.config.transfers,
                            small_transfers=self.config.small_transfers,
                            progress_interval=self.config.progress_interval,
                            retry_delays=self.retry_delays,
                            on_activity=self.on_activity)
        self._executor = executor
        try:
            if self.cancelled.is_set():
                raise Stopped()
            if p.work:
                self.on_phase(Phase.SYNCING)
            report = executor.run(p)
            self.approved = frozenset()
        finally:
            self._executor = None
            self.changes += len([a for a in executor.report.done
                                 if a.kind not in ("record", "drop")])
        if report.touched_remote_dirs:
            # Our own changes: bring the cached remote view up to date.
            self.remote.refresh(self.remote_snap, report.touched_remote_dirs)
        return RoundResult(p, report)

    def restore(self, question: MassDelete) -> None:
        """Forget that these files were ever synced, so that the next round
        copies them back from the side that still has them."""
        for path in (*question.in_dcache, *question.locally, *question.folders):
            self.state.drop(path)

    def _report_skipped(self, skipped: list[Skip]) -> None:
        """Log which files are skipped: one line per reason, and in watch
        mode only files that weren't skipped for that reason before."""
        new: dict[str, list[str]] = {}
        for skip in skipped:
            if self._reported.get(skip.path) != skip.reason:
                new.setdefault(skip.reason, []).append(skip.path)
        self._reported = {skip.path: skip.reason for skip in skipped}
        for reason, paths in new.items():
            examples = ", ".join(f"'{p}'" for p in paths[:MAX_EXAMPLES])
            if len(paths) > MAX_EXAMPLES:
                examples += f" and {len(paths) - MAX_EXAMPLES} more"
            logger.warning("Skipping %d: %s: %s", len(paths), reason, examples)

    def close(self) -> None:
        self.state.close()
        self.remote.close()
