"""What a :class:`~dcache_sync.watch.Watcher` is doing, for a user interface.

Texts for the user are not here, apart from error messages: a user interface
should make its own from the phase and the numbers, so it can translate them.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class Phase(Enum):
    STARTING = "starting"
    SCANNING = "scanning"      # looking for changes
    SYNCING = "syncing"        # carrying them out
    IDLE = "idle"              # up to date, apart from .errors, .skipped and .pending
    PAUSED = "paused"
    OFFLINE = "offline"        # dCache can't be reached; goes on by itself
    AUTH = "auth"              # dCache rejects the credentials
    FULL = "full"              # local disk, quota or pools are full
    CONFIRM = "confirm"        # many deletions; see Status.question
    ERROR = "error"            # the last round failed
    STOPPED = "stopped"


@dataclass(frozen=True)
class MassDelete:
    """The question whether many files may really be deleted. Answer it with
    ``Watcher.confirm_deletes()`` or ``Watcher.restore_deleted()``."""

    #: Files that would be deleted in dCache: they disappeared locally.
    in_dcache: tuple[str, ...]
    #: Files that would be moved to the local trash: they disappeared in dCache.
    locally: tuple[str, ...]
    #: Number of files that are synced now.
    total: int
    #: Folders that would be removed, on either side.
    folders: tuple[str, ...] = ()


@dataclass(frozen=True)
class Activity:
    """One change that was carried out."""

    #: The kind of Action, like "upload" or "delete_local".
    kind: str
    path: str
    #: The old path, after renaming. For a conflict: where our version is now.
    other: Optional[str] = None
    #: In bytes, if there was something to transfer.
    size: Optional[int] = None
    when: float = field(default_factory=time.time, compare=False)


@dataclass(frozen=True)
class Problem:
    """A file or folder that is not synced now."""

    path: str
    reason: str
    #: It went wrong and is tried again. Otherwise it's skipped on purpose.
    failed: bool = False


@dataclass(frozen=True)
class Contents:
    """What is synced in a folder. Skipped files are not included."""

    files: int
    folders: int
    #: In bytes.
    size: int


@dataclass(frozen=True)
class Limit:
    """One thing that limits how much fits in dCache."""

    #: "user" or "group" (quotas), "poolgroup", or "poolgroups" if there are more.
    kind: str
    #: In bytes.
    available: int
    total: int


@dataclass(frozen=True)
class Space:
    """How much more fits in dCache, about. Has at least one limit."""

    limits: tuple[Limit, ...]
    #: Files go to tape. Then a poolgroup gets space again by itself.
    tape: bool = False

    @property
    def tightest(self) -> Limit:
        return min(self.limits, key=lambda limit: limit.available)


@dataclass(frozen=True)
class Trash:
    """What is in the trash in dCache."""

    files: int
    #: In bytes.
    size: int


@dataclass(frozen=True)
class Status:
    phase: Phase
    #: The error, for OFFLINE, AUTH, FULL and ERROR.
    message: str = ""
    #: Number of files that failed or were skipped in the last complete round.
    errors: int = 0
    skipped: int = 0
    #: Which files those are.
    problems: tuple[Problem, ...] = ()
    question: Optional[MassDelete] = None
    #: With IDLE: what is in the folder.
    contents: Optional[Contents] = None
    #: With IDLE: something has changed since the last round looked, so there
    #: will be another round soon. (Set by the user interface; see
    #: ``Watcher.pending``.)
    pending: bool = False
    #: When this started (``time.time()``).
    since: float = field(default_factory=time.time, compare=False)


@dataclass(frozen=True)
class ProgressInfo:
    """How far the current part of a round is."""

    #: "read" (local files, for their checksums), "upload", "download", or
    #: another kind of Action, like "mkdir_remote". For those others, ``files``
    #: counts actions, and so does ``size``.
    kind: str
    files: int
    size: int
    #: None if not known beforehand.
    total_files: Optional[int]
    total_size: Optional[int]
    #: Bytes per second, lately.
    speed: float
    #: None if not known, for instance while all transfers are waiting in a queue.
    seconds_left: Optional[float]
    #: The files being transferred right now, and how long it takes to finish
    #: only these (None if the speed is not known yet).
    busy_files: int = 0
    busy_seconds_left: Optional[float] = None
    #: How much of the work is done, from 0 to 1. Not the same as the part of the
    #: bytes: a small file is also some work. None if not known.
    fraction: Optional[float] = None

    #: How many of the busy files have been sent completely, while dCache hasn't
    #: confirmed them for some seconds; and for how long, at most.
    waiting_files: int = 0
    waiting_seconds: float = 0.0

    #: While dCache has a queue: do only so many transfers at a time. Otherwise None.
    at_a_time: Optional[int] = None
    #: How many transfers are waiting in that queue, ours included; 0 if not known.
    queued: int = 0

    @property
    def transferring(self) -> bool:
        return self.kind in ("upload", "download")
