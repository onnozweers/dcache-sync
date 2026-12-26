"""Work that takes a while, without blocking the window."""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, Signal

logger = logging.getLogger("dcache_sync.gui")

_running: set["Job"] = set()


class Job(QObject):
    """Calls ``work()`` in a thread, and then ``done(result)`` or
    ``failed(exception)`` in the main thread. Or, if it was forgotten by then,
    only ``clean_up()``."""

    _finished = Signal(object, object)

    def __init__(self, work: Callable[[], Any], done: Callable[[Any], None],
                 failed: Callable[[Exception], None],
                 clean_up: Optional[Callable[[], None]] = None) -> None:
        super().__init__()
        self._work, self._done, self._failed = work, done, failed
        self._clean_up = clean_up
        self.forgotten = False
        self._finished.connect(self._on_finished)
        _running.add(self)                   # keep it until it's finished
        threading.Thread(target=self._run, daemon=True, name="dcache-sync-job").start()

    def forget(self) -> None:
        """The result is no longer interesting."""
        self.forgotten = True

    def _run(self) -> None:
        try:
            result, error = self._work(), None
        except Exception as exc:
            logger.debug("A job failed.", exc_info=True)
            result, error = None, exc
        self._finished.emit(result, error)

    def _on_finished(self, result: Any, error: Any) -> None:
        _running.discard(self)
        if self.forgotten:
            if self._clean_up is not None:
                self._clean_up()
            return
        if error is None:
            self._done(result)
        else:
            self._failed(error)
