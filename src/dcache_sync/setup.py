"""Connecting a local folder to a dCache folder, for ``init`` and the window."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Callable, Optional

from dcache_sync.config import META_DIR, Config
from dcache_sync.remote import Remote


class SetupError(Exception):
    """The folders can't be connected; the message is for the user."""


def check_connection(config: Config, connect: Callable[[Config], Remote],
                     create: bool = False) -> tuple[str, bool]:
    """Log in, and look at the dCache folder. Returns the user name (may be
    empty) and whether the folder exists (now)."""
    remote = connect(config)                 # fails early on a bad URL or login
    try:
        entry = remote.stat("")
        if entry is not None and not entry.is_dir:
            raise SetupError(f"'{config.remote_root}' in dCache is a file, not a folder.")
        if entry is None and create:
            remote.mkdir("")
        return remote.username(), entry is not None or create
    finally:
        remote.close()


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
