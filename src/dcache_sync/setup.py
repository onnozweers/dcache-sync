"""Connecting a local folder to a dCache folder, for ``init`` and the window."""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path
from typing import Callable, Optional

from dcache_sync.config import META_DIR, Config
from dcache_sync.remote import Remote, RemoteNotFound


class SetupError(Exception):
    """The folders can't be connected; the message is for the user."""


def _log_in(config: Config, connect: Callable[[Config], Remote]) -> Remote:
    from dcache_sync.agent import ask_again

    ask_again(config.tokenclient)            # the user is waiting for it
    return connect(config)


def check_connection(config: Config, connect: Callable[[Config], Remote],
                     create: bool = False) -> tuple[str, bool]:
    """Log in, and look at the dCache folder. Returns the user name (may be
    empty) and whether the folder exists (now)."""
    remote = _log_in(config, connect)        # fails early on a bad URL or login
    try:
        remote.check_auth()
        remote.check_door()
        entry = remote.stat("")
        if entry is not None and not entry.is_dir:
            raise SetupError(f"'{config.remote_root}' in dCache is a file, not a folder.")
        if entry is None and create:
            try:
                remote.mkdir("")
            except Exception as exc:
                if not _forbidden(exc):
                    raise
                raise SetupError(f"You are not allowed to make the folder "
                                 f"'{config.remote_root}' in dCache. A macaroon only works "
                                 "in a folder that exists already.") from exc
        return remote.username(), entry is not None or create
    finally:
        remote.close()


def parent(path: str) -> str:
    return path.rstrip("/").rpartition("/")[0] or "/"


def _folders(remote: Remote, path: str) -> list[str]:
    try:
        return sorted(remote.folders(path.strip("/")), key=lambda n: (n.casefold(), n))
    except RemoteNotFound:
        raise SetupError(f"There is no folder '{path}' in dCache.") from None


def _whole_dcache(config: Config) -> Config:
    return replace(config, remote_root="/")


def browse(config: Config, connect: Callable[[Config], Remote], path: str) -> list[str]:
    """The names of the folders in a dCache folder."""
    remote = _log_in(_whole_dcache(config), connect)
    try:
        return _folders(remote, path)
    finally:
        remote.close()


def start_browsing(config: Config, connect: Callable[[Config], Remote],
                   path: str = "") -> tuple[str, list[str], str]:
    """Where to start: in ``path``, or else in the user's home directory. If
    that isn't there, or we may not look in it, in the nearest folder above it.
    Returns that folder, the names of the folders in it, and the home directory."""
    remote = _log_in(_whole_dcache(config), connect)
    try:
        home = remote.home()                 # also fails if the login is wrong
        path = "/" + (path or home).strip("/")
        while True:
            try:
                return path, _folders(remote, path), home
            except Exception as exc:
                if path == "/" or not (isinstance(exc, SetupError) or _forbidden(exc)):
                    raise
            path = parent(path)
    finally:
        remote.close()


def whole_dcache_allowed(config: Config) -> bool:
    """Whether "/" may be synced: only if it's not really all of dCache, but the
    folder of a macaroon that was made with ``--chroot``."""
    from dcache_sync import macaroon

    found = macaroon.load(config.tokenfile) if config.tokenfile else None
    return found is not None and found.root != "/"


def _forbidden(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 403


def save(root: Path, config: Config) -> None:
    """Save the settings. If the folder was connected to another dCache folder
    before, forget what was synced: otherwise all files would seem to have been
    deleted there."""
    try:
        old: Optional[Config] = Config.load(root)
    except FileNotFoundError:
        old = None
    if old is not None and (old.remote_root, old.api) != (config.remote_root, config.api):
        for path in (root / META_DIR).glob("state.db*"):
            path.unlink()
    root.mkdir(parents=True, exist_ok=True)
    config.save(root)


def undo(root: Path, remove_root: bool = False) -> None:
    """Remove what ``save`` and looking for changes made in a folder that was
    not set up before. Don't use it after syncing: the trash is there too."""
    shutil.rmtree(root / META_DIR, ignore_errors=True)
    if remove_root:
        try:
            root.rmdir()                     # only if it's empty
        except OSError:
            pass


def sync_folder_around(root: Path) -> Optional[Path]:
    """Another dcache-sync folder that this folder is in."""
    return next((p for p in root.parents if Config.path_for(p).is_file()), None)
