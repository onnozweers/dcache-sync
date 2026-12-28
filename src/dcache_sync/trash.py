"""Looking in the trash, restoring files from it, and emptying it. There are two: in
the dCache folder (see ``AdaRemote.delete``) and in the local folder (see
``LocalFS.to_trash``).

Only what was found before is deleted: syncing goes on meanwhile, and what comes in
later, the user hasn't agreed to. A trash folder that the user chose is left alone,
because there may be other things in it.

A restored file is new for the sync, which then copies it to the other side.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from itertools import count
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Iterator, Optional

from dcache_sync.config import META_DIR, TRASH
from dcache_sync.errors import Kind, Stopped, classify
from dcache_sync.models import parent_of
from dcache_sync.remote import Remote, RemoteNotFound, parallel_map

logger = logging.getLogger(__name__)

#: What another_name() adds.
_AGAIN = re.compile(r"\.dcache-sync-[0-9a-f]{8}(?=/|$)")
#: In versions before 0.5.0. Other files may have names like this.
_AGAIN_OLD = re.compile(r"\.[0-9a-f]{8}$")


@dataclass(frozen=True)
class Item:
    """A file in the trash."""

    #: Where it is now: relative to the dCache folder, or a whole local path.
    path: str
    #: Where it was, relative to the synced folder.
    name: str
    #: When it was deleted, like "2026-12-28".
    day: str
    #: In bytes.
    size: int
    in_dcache: bool
    #: It's the second one or later with this name on this day.
    again: bool = False


@dataclass
class Found:
    items: list[Item] = field(default_factory=list)
    #: The folders in the trash that may be removed if they are empty.
    folders: list[str] = field(default_factory=list)

    @property
    def size(self) -> int:
        return sum(item.size for item in self.items)


@dataclass
class Result:
    done: int = 0
    failed: int = 0
    #: Why the first one failed.
    message: str = ""


def _found(files: dict[str, int], folders: list[str], in_dcache: bool,
           whole: Callable[[str], str]) -> Found:
    """``files`` has the size of each file, by its path in the trash."""
    items = []
    for path, size in files.items():
        day, _, name = path.partition("/")
        if not name:                         # not ours, but it can be deleted
            day, name = "", path
        original = _AGAIN.sub("", name)
        if original == name and _AGAIN_OLD.search(path) and _AGAIN_OLD.sub("", path) in files:
            original = _AGAIN_OLD.sub("", name)
        items.append(Item(whole(path), original, day, size, in_dcache, original != name))
    items.sort(key=lambda item: item.name)
    items.sort(key=lambda item: (item.day, item.again), reverse=True)
    return Found(items, folders)


def _not_there(exc: Exception) -> bool:
    return isinstance(exc, (RemoteNotFound, FileNotFoundError)) or (
        getattr(exc, "status_code", 0) == 404)


def _result(errors: Iterable[Optional[Exception]], what: str) -> Result:
    errors = list(errors)
    failed = [str(e) or type(e).__name__ for e in errors if e is not None]
    if failed:
        logger.warning("Could not %s %d file(s) from the trash: %s", what, len(failed), failed[0])
    return Result(len(errors) - len(failed), len(failed), failed[0] if failed else "")


def _by_name(items: Iterable[Item]) -> list[list[Item]]:
    """Together if they had the same name. The newest is first."""
    groups: dict[str, list[Item]] = defaultdict(list)
    for item in sorted(items, key=lambda item: (item.day, item.again), reverse=True):
        groups[item.name].append(item)
    return list(groups.values())


def _names(name: str) -> Iterator[str]:
    """The original name, and what to use if there is another file by now."""
    yield name
    path = PurePosixPath(name)
    for n in count(1):
        number = f" {n}" if n > 1 else ""
        yield str(path.with_name(
            f"{path.stem} (restored {date.today().isoformat()}{number}){path.suffix}"))


def _parents(paths: Iterable[str], top: str) -> list[str]:
    """All folders above these paths, up to and including ``top``."""
    folders = set()
    for path in paths:
        while path != top and (path := parent_of(path)) not in folders:
            folders.add(path)
    return list(folders)


# ---- in dCache ----

def look_in_dcache(remote: Remote) -> Found:
    files: dict[str, int] = {}
    folders = []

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
            folders.append(folder)
            for entry in entries:
                if entry.is_dir:
                    todo.append(entry.path)
                else:
                    files[entry.path[len(TRASH) + 1:]] = entry.size
    return _found(files, folders, True, lambda path: f"{TRASH}/{path}")


def _try(remote: Remote, act: Callable[[], None], on_done: Callable[[], None]
         ) -> Optional[Exception]:
    """Raises only if it makes no sense to go on with other files."""
    if remote.cancelled.is_set():
        raise Stopped()
    try:
        act()
    except Exception as exc:
        if classify(exc) in (Kind.OFFLINE, Kind.AUTH):
            raise
        return exc
    on_done()
    return None


def _discard(remote: Remote, path: str) -> None:
    try:
        remote.discard(path)
    except Exception as exc:
        if not _not_there(exc):
            raise


def _remove_folders(remote: Remote, folders: list[str]) -> None:
    """Those that are empty: dCache refuses the others."""
    levels: dict[int, list[str]] = {}
    for folder in folders:
        levels.setdefault(folder.count("/"), []).append(folder)
    for level in sorted(levels, reverse=True):
        parallel_map(lambda folder: _try(remote, lambda: _discard(remote, folder), lambda: None),
                     levels[level], remote.concurrency)


def empty_in_dcache(remote: Remote, found: Found,
                    on_done: Callable[[], None] = lambda: None) -> Result:
    """Raises an exception if dCache is gone, or rejects us."""
    paths = [item.path for item in found.items]
    for path in (*paths, *found.folders):
        if path.split("/")[0] != TRASH:
            raise ValueError(f"'{path}' is not in the trash")
    errors = parallel_map(
        lambda path: _try(remote, lambda: _discard(remote, path), on_done),
        paths, remote.concurrency)
    _remove_folders(remote, found.folders or _parents(paths, TRASH))
    return _result(errors, "delete")


def restore_in_dcache(remote: Remote, items: list[Item],
                      on_done: Callable[[], None] = lambda: None) -> Result:
    """Move files back to where they were, or to another name next to it if there is
    a file by now. Raises an exception if dCache is gone, or rejects us."""
    lock = threading.Lock()
    folders = {""}

    def restore(item: Item) -> None:
        for name in _names(item.name):
            if remote.stat(name) is not None:
                continue
            with lock:                       # two files may need the same new folder
                if parent_of(name) not in folders:
                    remote.mkdir(parent_of(name))
                    folders.add(parent_of(name))
            try:
                remote.move(item.path, name)
            except Exception:
                if remote.stat(name) is not None and remote.stat(item.path) is not None:
                    continue                 # someone was just before us
                raise
            logger.info("Restored '%s' in dCache.", name)
            return

    def restore_all(group: list[Item]) -> list[Optional[Exception]]:
        return [_try(remote, lambda: restore(item), on_done) for item in group]
    errors = parallel_map(restore_all, _by_name(items), remote.concurrency)
    _remove_folders(remote, _parents([item.path for item in items], TRASH))
    return _result((e for group in errors for e in group), "restore")


# ---- on this computer ----

def _local_trash(root: Path) -> str:
    return str(root / META_DIR / "trash")


def look_on_computer(root: Path) -> Found:
    trash = _local_trash(root)
    files: dict[str, int] = {}
    all_folders = []
    for folder, folders, names in os.walk(trash):
        all_folders.append(folder)
        # os.walk doesn't follow links, but calls them folders.
        links = [name for name in folders if os.path.islink(os.path.join(folder, name))]
        for name in names + links:
            path = os.path.join(folder, name)
            try:
                size = os.lstat(path).st_size
            except FileNotFoundError:
                continue
            files[Path(path).relative_to(trash).as_posix()] = size
    return _found(files, all_folders, False, lambda path: os.path.join(trash, *path.split("/")))


def _remove_local_folders(folders: list[str]) -> None:
    for folder in sorted(folders, key=len, reverse=True):
        try:
            os.rmdir(folder)
        except OSError:
            pass                             # not empty, or gone


def empty_on_computer(root: Path, found: Found,
                      on_done: Callable[[], None] = lambda: None) -> Result:
    errors: list[Optional[Exception]] = []
    for item in found.items:
        try:
            os.unlink(item.path)
            on_done()
            errors.append(None)
        except OSError as exc:
            errors.append(None if _not_there(exc) else exc)
    _remove_local_folders(found.folders or _local_parents(root, found.items))
    return _result(errors, "delete")


def _local_parents(root: Path, items: list[Item]) -> list[str]:
    trash = Path(_local_trash(root))
    folders = {folder for item in items for folder in Path(item.path).parents
               if folder == trash or trash in folder.parents}
    return [str(folder) for folder in folders]


def restore_on_computer(root: Path, items: list[Item],
                        on_done: Callable[[], None] = lambda: None) -> Result:
    errors: list[Optional[Exception]] = []
    for item in (item for group in _by_name(items) for item in group):
        try:
            target = next(path for path in (root.joinpath(*name.split("/"))
                                            for name in _names(item.name))
                          if not os.path.lexists(path))
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(item.path, target)
            logger.info("Restored '%s'.", target.relative_to(root).as_posix())
            on_done()
            errors.append(None)
        except OSError as exc:
            errors.append(exc)
    _remove_local_folders(_local_parents(root, items))
    return _result(errors, "restore")


# ---- both ----

def newest(items: Iterable[Item], path: str) -> list[Item]:
    """The last version of a file, or of all files in a folder, wherever it is."""
    path = path.strip("/")
    return [group[0] for group in _by_name(
        item for item in items if item.name == path or item.name.startswith(path + "/"))]
