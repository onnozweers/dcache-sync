"""Looking in the trash, and emptying it. There are two: in the dCache folder
(see ``AdaRemote.delete``) and in the local folder (see ``LocalFS.to_trash``).

Only what was found before is deleted: syncing goes on meanwhile, and what comes in
later, the user hasn't agreed to. A trash folder that the user chose is left alone,
because there may be other things in it.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from dcache_sync.config import META_DIR, TRASH
from dcache_sync.errors import Kind, Stopped, classify
from dcache_sync.remote import Remote, RemoteNotFound, parallel_map

logger = logging.getLogger(__name__)


@dataclass
class Found:
    #: Paths in the dCache folder, or on this computer.
    files: list[str] = field(default_factory=list)
    #: Folders above others come first.
    folders: list[str] = field(default_factory=list)
    #: In bytes.
    size: int = 0


@dataclass
class Result:
    deleted: int = 0
    failed: int = 0
    #: Why the first one failed.
    message: str = ""


def _not_there(exc: Exception) -> bool:
    return isinstance(exc, (RemoteNotFound, FileNotFoundError)) or (
        getattr(exc, "status_code", 0) == 404)


# ---- in dCache ----

def look_in_dcache(remote: Remote) -> Found:
    found = Found()

    def look(folder: str):
        if remote.cancelled.is_set():
            raise Stopped()
        try:
            return remote.list_sizes(folder)
        except RemoteNotFound:
            return None
    todo = [TRASH]
    while todo:
        batch, todo = todo, []
        for folder, entries in zip(batch, parallel_map(look, batch, remote.concurrency)):
            if entries is None:
                continue
            found.folders.append(folder)
            for entry in entries:
                if entry.is_dir:
                    todo.append(entry.path)
                else:
                    found.files.append(entry.path)
                    found.size += entry.size
    return found


def empty_in_dcache(remote: Remote, found: Found,
                    on_deleted: Callable[[], None] = lambda: None) -> Result:
    """Raises an exception if dCache is gone, or rejects us."""

    def delete(path: str) -> Optional[Exception]:
        if remote.cancelled.is_set():
            raise Stopped()
        if path.split("/")[0] != TRASH:
            raise ValueError(f"'{path}' is not in the trash")
        try:
            remote.discard(path)
        except Exception as exc:
            if _not_there(exc):
                return None
            if classify(exc) in (Kind.OFFLINE, Kind.AUTH):
                raise
            return exc
        on_deleted()
        return None
    errors = parallel_map(delete, found.files, remote.concurrency)
    # A folder that got new files stays.
    levels: dict[int, list[str]] = {}
    for folder in found.folders:
        levels.setdefault(folder.count("/"), []).append(folder)
    for level in sorted(levels, reverse=True):
        parallel_map(delete, levels[level], remote.concurrency)
    return _result(errors)


def _result(errors: list[Optional[Exception]]) -> Result:
    failed = [str(e) or type(e).__name__ for e in errors if e is not None]
    if failed:
        logger.warning("Could not delete %d file(s) from the trash: %s", len(failed), failed[0])
    return Result(len(errors) - len(failed), len(failed), failed[0] if failed else "")


# ---- on this computer ----

def look_on_computer(root: Path) -> Found:
    found = Found()
    for folder, folders, files in os.walk(root / META_DIR / "trash"):
        found.folders.append(folder)
        # os.walk doesn't follow links, but calls them folders.
        links = [name for name in folders if os.path.islink(os.path.join(folder, name))]
        for name in files + links:
            path = os.path.join(folder, name)
            try:
                found.size += os.lstat(path).st_size
            except FileNotFoundError:
                continue
            found.files.append(path)
    return found


def empty_on_computer(found: Found, on_deleted: Callable[[], None] = lambda: None) -> Result:
    errors: list[Optional[Exception]] = []
    for path in found.files:
        try:
            os.unlink(path)
            on_deleted()
            errors.append(None)
        except OSError as exc:
            errors.append(None if _not_there(exc) else exc)
    for folder in reversed(found.folders):
        try:
            os.rmdir(folder)
        except OSError:
            pass                             # not empty, or gone
    return _result(errors)
