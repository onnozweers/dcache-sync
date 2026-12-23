"""Only one ``sync`` or ``watch`` at a time for a folder, on this computer.

The operating system holds the lock, so it disappears with the process,
also after a crash. (Another computer syncing with the same dCache folder is
fine; that is what the checks before each step are for.)
"""

from __future__ import annotations

import os
from pathlib import Path

from dcache_sync.config import META_DIR

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


class AlreadyRunning(Exception):
    pass


class FolderLock:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / META_DIR / "lock"

    def __enter__(self) -> "FolderLock":
        self._file = open(self.path, "a+", encoding="ascii")
        try:
            if fcntl is not None:
                fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                self._file.seek(1000)  # leave the start readable for others
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self._file.seek(0)
            pid = self._file.read(20).strip()
            self._file.close()
            raise AlreadyRunning(
                f"dcache-sync is already running for '{self.root}'"
                + (f" (process {pid})" if pid else "") + ".") from None
        self._file.seek(0)
        self._file.truncate()
        self._file.write(f"{os.getpid()}\n")
        self._file.flush()
        return self

    def __exit__(self, *args: object) -> None:
        # The file stays: removing it could let two processes lock two
        # different files with the same name.
        self._file.close()
