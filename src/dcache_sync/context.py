"""Which dcache-sync folder a thread works for, so that a program that syncs
several folders can tell whose log message it is.

Threads don't inherit this from the thread that starts them, so give new ones
``inherit()``, for instance as the initializer of a ThreadPoolExecutor.
"""

from __future__ import annotations

import threading
from typing import Callable

_local = threading.local()


def current_folder() -> str:
    """The local folder, or "" if the thread doesn't work for one."""
    return getattr(_local, "folder", "")


def set_folder(folder: str) -> None:
    _local.folder = folder


def inherit() -> Callable[[], None]:
    """A function that lets another thread work for the same folder as this one."""
    folder = current_folder()
    return lambda: set_folder(folder)
