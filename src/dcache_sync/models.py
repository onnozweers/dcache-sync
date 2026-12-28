"""Data models shared by the scanners, the planner and the executor.

All paths in dcache-sync are *relative* POSIX paths inside the sync root,
without a leading slash (``"reports/2026/q4.pdf"``). The root itself is
``""``. Translating them to local OS paths or absolute dCache paths is
the job of :mod:`dcache_sync.localfs` and :mod:`dcache_sync.remote`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Optional


@dataclass(frozen=True)
class Entry:
    """A file or directory as seen on one side (local or remote)."""

    path: str
    is_dir: bool
    size: int = 0
    #: Checksums by algorithm, e.g. ``{"adler32": "0a1b2c3d"}``.
    #: Lower-case algorithm names and lower-case hex values.
    checksums: dict[str, str] = field(default_factory=dict)
    #: Modification time in seconds since the epoch (UTC).
    mtime: Optional[float] = None
    #: Identity of the file on its side. Remote: the dCache PNFS ID,
    #: which never changes for a given content because dCache files are
    #: write-once, and is kept on a move. Local: ``"<dev>:<inode>"``.
    fileid: Optional[str] = None
    #: Remote only: False if the file is only on tape (NEARLINE) or
    #: unavailable, so it cannot be downloaded without staging.
    online: bool = True
    #: Remote only: not online, but not on tape either, e.g. because its pool
    #: is down.
    unavailable: bool = False
    #: Local only: modification time in nanoseconds, used to detect
    #: changes cheaply without recomputing checksums.
    mtime_ns: Optional[int] = None

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).name


@dataclass
class Snapshot:
    """The state of one side at the time of a scan.

    ``failed`` holds the relative paths of directories that could not be
    read. Nothing under them may be interpreted as deleted.
    ``unstable`` holds paths that exist but should not be touched this
    round, e.g. a local file that is still being written or a remote
    file that has no checksum yet (upload in progress).
    """

    entries: dict[str, Entry] = field(default_factory=dict)
    failed: set[str] = field(default_factory=set)
    unstable: set[str] = field(default_factory=set)
    #: Those of ``unstable`` that only changed too recently.
    recent: set[str] = field(default_factory=set)

    def is_uncertain(self, path: str) -> bool:
        """True if this path or one of its parents could not be scanned."""
        if path in self.unstable:
            return True
        for failed in self.failed:
            if failed == "" or path == failed or path.startswith(failed + "/"):
                return True
        return False


@dataclass(frozen=True)
class BaseRecord:
    """What both sides agreed on after the last successful sync of a path."""

    path: str
    is_dir: bool
    size: int = 0
    #: ``"adler32:<hex>"`` (preferred) or ``"md5:<hex>"``.
    checksum: Optional[str] = None
    remote_fileid: Optional[str] = None
    local_mtime_ns: Optional[int] = None


def parent_of(path: str) -> str:
    """Relative path of the parent directory; ``""`` for the root's children."""
    parent = str(PurePosixPath(path).parent)
    return "" if parent == "." else parent


def another_name(path: str) -> str:
    """In the trash, for a file with the same name as one that is there already."""
    return f"{path}.dcache-sync-{uuid.uuid4().hex[:8]}"


def is_under(path: str, directory: str) -> bool:
    """True if ``path`` is ``directory`` itself or inside it."""
    return directory == "" or path == directory or path.startswith(directory + "/")
