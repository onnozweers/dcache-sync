"""Runs a Watcher for one folder in its own thread, and tells the window
about it. Everything here is called in the main thread, unless noted."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices

from dcache_sync.config import Config
from dcache_sync.context import set_folder
from dcache_sync.errors import Kind, classify
from dcache_sync.lock import AlreadyRunning, FolderLock
from dcache_sync.status import (
    Activity, MassDelete, Phase, Problem, ProgressInfo, Space, Status, Trash,
)
from dcache_sync.sync import Syncer
from dcache_sync.watch import Watcher

if TYPE_CHECKING:
    from dcache_sync.macaroon import Macaroon

logger = logging.getLogger("dcache_sync.gui")

#: Try to start again after this many seconds, for instance if ``watch`` was
#: running in a terminal.
RETRY = 15


class Folder(QObject):
    #: Status or progress has changed.
    changed = Signal()
    #: The thread has ended.
    ended = Signal()
    #: Changes that were carried out: a list of Activity, oldest first.
    activity = Signal(list)

    _status_from_thread = Signal(object)
    _ended_in_thread = Signal(object)

    def __init__(self, root: Path, make_syncer: Callable[[Path], Syncer]) -> None:
        super().__init__()
        self.root = root
        self.status = Status(Phase.STARTING)
        #: Refreshed every second.
        self.progress: Optional[ProgressInfo] = None
        #: How much more fits in dCache, if we know.
        self.space: Optional[Space] = None
        #: What is in the trash in dCache, if we know.
        self.trash: Optional[Trash] = None
        #: What could not be synced in the last complete round.
        self.problems: tuple[Problem, ...] = ()
        #: The question that was answered, until something happens with it.
        self.answered: Optional[MassDelete] = None
        self.remote_root = ""
        self.remote_trash: Optional[str] = None
        #: The file with the token, and the macaroon in it, if there is one.
        self.tokenfile: Optional[str] = None
        #: The oidc-agent account.
        self.tokenclient: Optional[str] = None
        self.macaroon: Optional[Macaroon] = None
        self._token_seen: Optional[tuple] = None
        self._new: deque[Activity] = deque()     # filled by other threads
        self._make_syncer = make_syncer
        self._watcher: Optional[Watcher] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        # What the user wants, also while there is no Watcher.
        self._paused = False
        self._stopping = False
        self._restarting = False
        self._changes: list[Callable[[], None]] = []
        # Signals from another thread arrive in the main thread.
        self._status_from_thread.connect(self._set_status)
        self._ended_in_thread.connect(self._on_ended)
        self._poll = QTimer(self, interval=1000)
        self._poll.timeout.connect(self._refresh)
        self._retry = QTimer(self, interval=RETRY * 1000, singleShot=True)
        self._retry.timeout.connect(self.start)

    # ---- what the user can do ----

    def start(self) -> None:
        if self.running or self._stopping:
            return
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"dcache-sync {self.root}")
        self._thread.start()
        self._poll.start()

    def pause(self, finish: bool = False) -> None:
        with self._lock:
            self._paused = True
            if self._watcher is not None:
                self._watcher.pause(finish)
        if not self.running:
            self._retry.stop()
            self._set_status(Status(Phase.PAUSED))
        self._refresh()

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            if self._watcher is not None:
                self._watcher.resume()
        if not self.running:
            self._set_status(Status(Phase.STARTING))
            self.start()
        self._refresh()

    def answer(self, question: MassDelete, delete: bool) -> None:
        """May these files be deleted? Otherwise they are copied back."""
        with self._lock:
            if self._watcher is None:
                return
            if delete:
                self._watcher.confirm_deletes(question)
            else:
                self._watcher.restore_deleted(question)
        self.answered = question
        self._refresh()

    def trash_changed(self, restored: bool = False) -> None:
        """Files were deleted from the trash, or restored."""
        with self._lock:
            if self._watcher is not None:
                self._watcher.trash_changed(restored)

    def trash_seen(self, trash: Trash) -> None:
        """This is in the trash in dCache now."""
        with self._lock:
            if self._watcher is not None:
                self._watcher.trash_seen(trash)
        self._refresh()

    def stop(self, finish: bool = False) -> None:
        """Stop for good; ``ended`` follows."""
        self._stopping = True
        self._retry.stop()
        with self._lock:
            if self._watcher is not None:
                self._watcher.stop(finish)
        if not self.running:
            self._set_status(Status(Phase.STOPPED))
            self.ended.emit()
        self._refresh()

    def restart(self, finish: bool = False, change: Callable[[], None] = lambda: None) -> None:
        """Stop, call ``change()`` when nothing is running, and start again."""
        if self._stopping:
            return
        self._retry.stop()
        self._changes.append(change)
        if self.running:
            self._restarting = True
            with self._lock:
                if self._watcher is not None:
                    self._watcher.stop(finish)
            self._refresh()
            return
        self._make_changes()
        if not self._paused:
            self._set_status(Status(Phase.STARTING))
            self.start()

    def _make_changes(self) -> None:
        changes, self._changes = self._changes, []
        for change in changes:
            change()

    def stop_now(self) -> None:
        """Don't finish the current files after all."""
        if self._stopping:
            self.stop()
        elif self._restarting:
            self.restart()
        else:
            self.pause()

    def open(self) -> None:
        """Show it in the file manager."""
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.root)))

    @property
    def name(self) -> str:
        """Where it is, as short as possible."""
        home = Path.home()
        return f"~/{self.root.relative_to(home)}" if home in self.root.parents else str(self.root)

    @property
    def running(self) -> bool:
        return self._thread is not None

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def finishing(self) -> bool:
        watcher = self._watcher
        return watcher is not None and watcher.finishing and self.busy_files > 0

    @property
    def busy_files(self) -> int:
        """Number of files that are being transferred."""
        return self.progress.busy_files if (
            self.progress and self.progress.transferring) else 0

    # ---- in the main thread ----

    def _look_at_token(self) -> None:
        path = self.tokenfile
        if not path:
            self.macaroon = self._token_seen = None
            return
        from dcache_sync import macaroon

        path = str(Path(path).expanduser())
        found = macaroon.signature(path)
        if found is not None and (path, found) != self._token_seen:
            self._token_seen = path, found
            self.macaroon = macaroon.load(path)

    @property
    def macaroon_saved(self) -> float:
        """Since when we have this macaroon."""
        return self._token_seen[1][2] / 1e9 if self._token_seen else 0

    @property
    def macaroon_warning(self) -> int:
        """How urgent it is to ask for a new one: 0, 1 or 2."""
        if self.macaroon is None or self.macaroon.expires is None:
            return 0
        from dcache_sync.macaroon import warning

        return warning(self.macaroon.expires, self.macaroon_saved, time.time())

    @property
    def macaroon_expired(self) -> bool:
        """Whether that is why we can't log in (from a minute before)."""
        return (self.status.phase is Phase.AUTH and self.macaroon is not None
                and self.macaroon.expires is not None
                and self.macaroon.expires - time.time() <= 60)

    def use_macaroon(self, token: str) -> None:
        """Replace the macaroon. The sync notices it by itself."""
        from dcache_sync import macaroon

        macaroon.save(self.tokenfile, token)
        self._try_again()

    def log_in(self) -> None:
        """Try again with oidc-agent, which may ask for the password now."""
        from dcache_sync import agent

        agent.ask_again(self.tokenclient)
        self._try_again()

    @property
    def waits_for_agent(self) -> bool:
        """oidc-agent doesn't answer; maybe it's asking for the password."""
        from dcache_sync import agent

        return (self.tokenclient is not None and agent.is_slow()
                and self.status.phase in (Phase.STARTING, Phase.SCANNING, Phase.SYNCING))

    def _try_again(self) -> None:
        if not self.running and not self._paused:        # it couldn't start
            self._retry.stop()
            self.start()
        self._refresh()

    def _refresh(self) -> None:
        self._look_at_token()
        watcher = self._watcher
        self.progress = watcher.progress if watcher is not None else None
        self.space = watcher.space if watcher is not None else None
        self.trash = watcher.trash if watcher is not None else None
        if self.status.phase is Phase.IDLE:
            pending = watcher is not None and watcher.pending
            if pending != self.status.pending:
                self.status = replace(self.status, pending=pending)
        new = [self._new.popleft() for _ in range(len(self._new))]
        if new:
            self.activity.emit(new)
        self.changed.emit()

    def _set_status(self, status: Status) -> None:
        self.status = status
        self.answered = None
        if status.phase is Phase.IDLE:
            self.problems = status.problems
        self._refresh()

    def _on_ended(self, status: Optional[Status]) -> None:
        self._thread = None
        self._poll.stop()
        self._make_changes()
        if self._stopping:
            self._set_status(Status(Phase.STOPPED))
            self.ended.emit()
            return
        restarting, self._restarting = self._restarting, False
        if self._paused:
            self._set_status(Status(Phase.PAUSED))
            return
        if restarting:
            self._set_status(Status(Phase.STARTING))
            self.start()
            return
        # It couldn't start, or there is a bug. Maybe it works later.
        self._set_status(status or Status(Phase.ERROR))
        self._retry.start()

    # ---- in the thread ----

    def _run(self) -> None:
        problem: Optional[Status] = None
        set_folder(str(self.root))
        try:
            config = Config.load(self.root)
            self.remote_root, self.remote_trash = config.remote_root, config.trash_folder
            self.tokenfile, self.tokenclient = config.tokenfile, config.tokenclient
            with FolderLock(self.root):
                syncer = self._make_syncer(self.root)
                try:
                    self._watch(syncer)
                finally:
                    with self._lock:
                        self._watcher = None
                    syncer.close()
        except Exception as exc:
            if not isinstance(exc, (AlreadyRunning, FileNotFoundError)):
                logger.debug("Syncing '%s' stopped.", self.root, exc_info=True)
            logger.error("%s", exc)
            kinds = {Kind.OFFLINE: Phase.OFFLINE, Kind.AUTH: Phase.AUTH, Kind.FULL: Phase.FULL}
            problem = Status(kinds.get(classify(exc), Phase.ERROR),
                             str(exc) or type(exc).__name__)
        self._ended_in_thread.emit(problem)

    def _watch(self, syncer: Syncer) -> None:
        watcher = Watcher(syncer)
        syncer.on_activity = self._new.append
        watcher.on_status = self._status_from_thread.emit
        with self._lock:
            # The user may have clicked while we were starting.
            if self._stopping or self._restarting:
                return
            if self._paused:
                watcher.pause()
            self._watcher = watcher
        watcher.run()
