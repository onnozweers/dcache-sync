"""The local side: scanning the sync folder and changing files safely."""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import shutil
import socket
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Iterable, Optional

from dcache_sync import checksum as cks
from dcache_sync.config import META_DIR
from dcache_sync.errors import Stopped
from dcache_sync.models import Entry, Snapshot, another_name
from dcache_sync.progress import Progress
from dcache_sync.state import State

logger = logging.getLogger("dcache_sync.local")

#: Downloads in progress have names that end with this.
PART_SUFFIX = ".dcache-sync-part"
#: Continue downloads of files of at least this size.
RESUME_SIZE = 10_000_000

#: True on file systems that usually ignore case (macOS, Windows).
CASE_INSENSITIVE = sys.platform in ("darwin", "win32")

_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.I)
_WINDOWS_BAD_CHARS = re.compile(r'[<>:"\\|?*\x00-\x1f]')


class Ignore:
    """Decides which paths are not synced, from shell-style patterns.

    A pattern without ``/`` matches any single path component (so
    ``.DS_Store`` is ignored in every directory); a pattern with ``/``
    matches the whole relative path.
    """

    def __init__(self, patterns: list[str]) -> None:
        self.name_patterns = [p for p in patterns if "/" not in p]
        self.path_patterns = [p.strip("/") for p in patterns if "/" in p]

    def __call__(self, rel: str) -> bool:
        for part in PurePosixPath(rel).parts:
            if any(fnmatch.fnmatchcase(part, p) for p in self.name_patterns):
                return True
        return any(fnmatch.fnmatchcase(rel, p) for p in self.path_patterns)


def name_problem(rel: str) -> Optional[str]:
    """Why a remote path can't be created locally on this OS, or None."""
    for part in PurePosixPath(rel).parts:
        if sys.platform == "win32":
            if _WINDOWS_BAD_CHARS.search(part):
                return "contains a character that Windows does not allow"
            if part.endswith((" ", ".")):
                return "ends with a space or dot, which Windows does not allow"
            if _WINDOWS_RESERVED.match(part):
                return "is a reserved name on Windows"
    return None


def conflict_name(rel: str, when: Optional[datetime] = None) -> str:
    """``dir/report.docx`` -> ``dir/report (conflict 2026-12-20 1530 laptop).docx``."""
    when = when or datetime.now()
    host = socket.gethostname().split(".")[0] or "local"
    p = PurePosixPath(rel)
    stem, suffix = p.stem, p.suffix
    if p.name.startswith(".") and not suffix:
        stem, suffix = p.name, ""
    name = f"{stem} (conflict {when:%Y-%m-%d %H%M%S} {host}){suffix}"
    return str(p.with_name(name))


class StillChanging(Exception):
    """The file is changed while we read it."""


class LocalFS:
    #: While reading a file, look this often (in seconds) whether it changes.
    LOOK = 1.0

    def __init__(self, root: Path, ignore: Ignore, settle_time: float = 2.0,
                 progress_interval: float = 0) -> None:
        self.root = root
        self.ignore = ignore
        self.settle_time = settle_time
        self.progress_interval = progress_interval
        self.meta = root / META_DIR
        self.tmp_dir = self.meta / "tmp"
        self.trash_dir = self.meta / "trash"
        #: Set to break off scanning; it raises Stopped.
        self.cancelled = threading.Event()
        #: While scanning.
        self.progress: Optional[Progress] = None

    def _check_cancelled(self, _bytes: int = 0) -> None:
        if self.cancelled.is_set():
            raise Stopped()

    def abs(self, rel: str) -> Path:
        return self.root.joinpath(*PurePosixPath(rel).parts) if rel else self.root

    # ---- scanning ----

    def scan(self, state: State) -> Snapshot:
        """Walk the folder. Checksums come from the cache when a file's
        size, mtime and inode are unchanged; otherwise it is read, unless it is
        probably still being written."""
        if not self.meta.is_dir():
            # The folder is gone or replaced (e.g. an unmounted disk).
            # Treating that as "everything deleted" would wipe the remote.
            raise RuntimeError(
                f"The dcache-sync folder '{self.root}' is missing or has no {META_DIR} "
                "directory. Is the disk mounted? Nothing was synced."
            )
        snap = Snapshot()
        with Progress("Reading local files for checksums:", self.progress_interval,
                      kind="read") as progress:
            self.progress = progress
            try:
                self._walk("", snap, state, progress)
            finally:
                self.progress = None
        state.forget_cache({p for p, e in snap.entries.items() if not e.is_dir})
        return snap

    def _walk(self, rel_dir: str, snap: Snapshot, state: State, progress: Progress) -> None:
        try:
            with os.scandir(self.abs(rel_dir)) as it:
                children = list(it)
        except OSError as exc:
            logger.warning("Cannot read local folder '%s': %s", rel_dir or ".", exc)
            snap.failed.add(rel_dir)
            return

        for child in children:
            self._check_cancelled()
            rel = f"{rel_dir}/{child.name}" if rel_dir else child.name
            if self.ignore(rel):
                continue
            try:
                if child.is_symlink():
                    logger.info("Skipping symbolic link '%s'.", rel)
                    continue
                st = child.stat(follow_symlinks=False)
            except OSError as exc:
                logger.warning("Cannot read '%s': %s", rel, exc)
                snap.unstable.add(rel)
                continue
            if child.is_dir(follow_symlinks=False):
                snap.entries[rel] = Entry(rel, True, mtime=st.st_mtime)
                self._walk(rel, snap, state, progress)
                continue
            if not child.is_file(follow_symlinks=False):
                continue  # sockets, devices, fifos
            fileid = f"{st.st_dev}:{st.st_ino}"
            sums = state.cached_checksums(rel, st.st_size, st.st_mtime_ns, fileid)
            # A time far in the future says nothing: the clock has been wrong.
            # (Not the time when the scan began: that may be minutes ago.)
            if abs(time.time() - st.st_mtime) < self.settle_time:
                self._leave(rel, snap)       # probably still being written
                sums = sums or {}
            elif sums is None or "adler32" not in sums:
                progress.begin(st.st_size)
                ok = False
                try:
                    sums = self._read(rel, st, progress)
                    ok = True
                    state.cache_checksums(rel, st.st_size, st.st_mtime_ns, fileid, sums)
                except StillChanging:
                    self._leave(rel, snap)
                    sums = {}
                except OSError as exc:
                    logger.warning("Cannot read '%s': %s", rel, exc)
                    snap.unstable.add(rel)
                    continue
                finally:
                    progress.end(ok)
            snap.entries[rel] = Entry(
                rel, False, size=st.st_size, checksums=sums, mtime=st.st_mtime,
                fileid=fileid, mtime_ns=st.st_mtime_ns,
            )

    @staticmethod
    def _leave(rel: str, snap: Snapshot) -> None:
        """Leave a file for a next round."""
        snap.unstable.add(rel)
        snap.recent.add(rel)
        logger.debug("'%s' is still changing; leaving it for the next round.", rel)

    def _read(self, rel: str, st: os.stat_result, progress: Progress) -> dict[str, str]:
        """Compute the checksum. Raises StillChanging if the file isn't as in
        ``st`` any more; for instance if copying it paused for a while."""
        path = self.abs(rel)
        looked = time.monotonic()

        def look() -> None:
            now = path.stat()
            if (now.st_size, now.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
                raise StillChanging()

        def on_bytes(n: int) -> None:
            nonlocal looked
            self._check_cancelled()
            progress.add(n)
            if time.monotonic() - looked >= self.LOOK:
                look()
                looked = time.monotonic()
        sums = cks.compute(str(path), on_bytes=on_bytes)
        look()
        return sums

    def checksums_for(self, rel: str, algorithms: tuple[str, ...]) -> dict[str, str]:
        return cks.compute(str(self.abs(rel)), algorithms, on_bytes=self._check_cancelled)

    def unchanged_since_scan(self, entry: Entry) -> bool:
        """Cheap check, right before a destructive step, that the file is
        still exactly what the scan saw."""
        try:
            st = self.abs(entry.path).stat()
        except FileNotFoundError:
            return False
        return st.st_size == entry.size and st.st_mtime_ns == entry.mtime_ns

    # ---- changing files ----

    @staticmethod
    def part_name(remote: Entry) -> Optional[str]:
        """The name of the temporary file for a download that can be continued, also in
        a next round; or None. In dCache, a file with the same ID always has the same
        contents."""
        if remote.size < RESUME_SIZE or not re.fullmatch(r"[0-9A-Za-z]+", remote.fileid or ""):
            return None
        return f"{remote.fileid}{PART_SUFFIX}"

    def tmp_path(self, remote: Entry) -> Path:
        """Where to download a file to, before it's moved into place."""
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        return self.tmp_dir / (self.part_name(remote) or f"{uuid.uuid4().hex}{PART_SUFFIX}")

    def clear_tmp(self, wanted: Iterable[Entry] = ()) -> None:
        """Remove downloads that were never finished, e.g. after a crash. Keep those
        of the files in dCache that are ``wanted``."""
        keep = {self.part_name(remote) for remote in wanted}
        for tmp in self.tmp_dir.glob(f"*{PART_SUFFIX}"):
            if tmp.name in keep:
                continue
            try:
                tmp.unlink()
                logger.info("Removed unfinished download '%s'.", tmp.name)
            except OSError as exc:
                logger.warning("Could not remove unfinished download '%s': %s", tmp, exc)

    def install(self, tmp: Path, rel: str, mtime: Optional[float]) -> os.stat_result:
        """Move a downloaded temp file into place, atomically."""
        target = self.abs(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        if mtime is not None:
            os.utime(tmp, (mtime, mtime))
        os.replace(tmp, target)
        return target.stat()

    def to_trash(self, rel: str) -> None:
        """Move a file or directory into ``.dcache-sync/trash/<date>/``, so a
        deletion that came from the other side can still be undone."""
        src = self.abs(rel)
        day = datetime.now().strftime("%Y-%m-%d")
        dest = self.trash_dir / day / Path(*PurePosixPath(rel).parts)
        if dest.exists():
            dest = dest.with_name(another_name(dest.name))
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))

    def rmdir(self, rel: str) -> bool:
        """Remove an empty directory. Returns False if it is not empty."""
        try:
            self.abs(rel).rmdir()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def mkdir(self, rel: str) -> None:
        self.abs(rel).mkdir(parents=True, exist_ok=True)

    def move(self, old: str, new: str) -> None:
        target = self.abs(new)
        if target.exists():
            raise FileExistsError(f"'{new}' already exists locally.")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(self.abs(old), target)

    def stat_entry(self, rel: str, checksums: dict[str, str]) -> Entry:
        st = self.abs(rel).stat()
        return Entry(rel, False, size=st.st_size, checksums=checksums, mtime=st.st_mtime,
                     fileid=f"{st.st_dev}:{st.st_ino}", mtime_ns=st.st_mtime_ns)
