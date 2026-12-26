"""The Log tab, and the log file."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable, Optional

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QFont, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QHBoxLayout, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QVBoxLayout, QWidget,
)

from dcache_sync.context import current_folder
from dcache_sync.gui.texts import tr

#: Remember this many messages.
MAX_ENTRIES = 10_000
#: The log file, and this many older ones, of at most this many bytes.
FILE_SIZE = 5_000_000
OLD_FILES = 2
#: After a start, show this much of what was in the file already.
READ_BACK = 500_000

FORMAT = "%(asctime)s %(levelname)-8s [%(folder)s] %(message)s"
LINE = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (DEBUG|INFO|WARNING|ERROR|CRITICAL) +"
                  r"\[(.*?)\] (.*)")


@dataclass(frozen=True)
class Entry:
    when: str                                # 2026-12-26 10:30:00
    level: int
    folder: str
    text: str

    def line(self, with_folder: bool = False) -> str:
        name = f"[{Path(self.folder).name}] " if with_folder and self.folder else ""
        return f"{self.when} {logging.getLevelName(self.level):8} {name}{self.text}"


def default_file() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Logs/dcache-sync/gui.log"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "dcache-sync/gui.log"
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(state) / "dcache-sync/gui.log"


def _add_folder(record: logging.LogRecord) -> bool:
    record.folder = current_folder()         # this runs in the thread that logs
    return True


def file_handler(path: Path) -> logging.Handler:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600)
    handler = RotatingFileHandler(path, maxBytes=FILE_SIZE, backupCount=OLD_FILES,
                                  encoding="utf-8", errors="replace")
    handler.setFormatter(logging.Formatter(FORMAT, "%Y-%m-%d %H:%M:%S"))
    handler.addFilter(_add_folder)
    return handler


def read_back(path: Path) -> list[Entry]:
    """The last messages in the log file."""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - READ_BACK))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    entries: list[Entry] = []
    for line in lines:
        m = LINE.fullmatch(line)
        if m:
            entries.append(Entry(m[1], getattr(logging, m[2]), m[3], m[4]))
        elif entries:                        # a message of several lines
            last = entries[-1]
            entries[-1] = Entry(last.when, last.level, last.folder, f"{last.text}\n{line}")
    return entries


class Store(logging.Handler):
    """Collects messages from all threads, for the Log tab."""

    def __init__(self) -> None:
        super().__init__()
        self._new: deque[Entry] = deque(maxlen=MAX_ENTRIES)
        self._new_lock = threading.Lock()
        self._formatter = logging.Formatter()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()
            if record.exc_info:
                text += "\n" + self._formatter.formatException(record.exc_info)
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
            entry = Entry(when, record.levelno, current_folder(), text)
        except Exception:
            self.handleError(record)
            return
        with self._new_lock:
            self._new.append(entry)

    def take(self) -> list[Entry]:
        with self._new_lock:
            new = list(self._new)
            self._new.clear()
        return new


class LogTab(QWidget):
    def __init__(self, store: Store, earlier: Iterable[Entry] = ()) -> None:
        super().__init__()
        self.store = store
        self.entries: deque[Entry] = deque(earlier, maxlen=MAX_ENTRIES)
        self._folder = ""
        self._names = False
        self.level = QComboBox()
        self.level.addItem(tr("Everything"), 0)
        self.level.addItem(tr("Warnings and errors"), logging.WARNING)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Search"))
        self.search.setClearButtonEnabled(True)
        self.copy_button = QPushButton(tr("Copy"))
        self.copy_button.clicked.connect(self._copy)
        self.save_button = QPushButton(tr("Save as…"))
        self.save_button.clicked.connect(self._ask_file)
        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.view.setMaximumBlockCount(MAX_ENTRIES)
        font = QFont("monospace")
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.view.setFont(font)
        top = QHBoxLayout()
        top.addWidget(self.level)
        top.addWidget(self.search, stretch=1)
        top.addWidget(self.copy_button)
        top.addWidget(self.save_button)
        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.view)
        self.level.currentIndexChanged.connect(self.rebuild)
        # Not for each letter: there may be many lines.
        self._typing = QTimer(self, interval=250, singleShot=True)
        self._typing.timeout.connect(self.rebuild)
        self.search.textChanged.connect(lambda _: self._typing.start())
        self._timer = QTimer(self, interval=500)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self.rebuild()

    def show_folder(self, folder: Optional[Path], names: bool = False) -> None:
        """Only this one, or all; with ``names``, each line tells which."""
        name = str(folder) if folder else ""
        if (name, names) != (self._folder, self._names):
            self._folder, self._names = name, names
            self.rebuild()

    def _line(self, entry: Entry) -> str:
        return entry.line(self._names)

    def _wanted(self, entry: Entry) -> bool:
        # What isn't about any folder is shown with each of them.
        return (entry.level >= self.level.currentData()
                and (not self._folder or entry.folder in ("", self._folder))
                and self.search.text().strip().lower() in self._line(entry).lower())

    def refresh(self) -> None:
        new = self.store.take()
        self.entries.extend(new)
        self._add([e for e in new if self._wanted(e)])

    def rebuild(self) -> None:
        self.view.clear()
        self._add([e for e in self.entries if self._wanted(e)])
        self._to_end()

    def _add(self, entries: list[Entry]) -> None:
        if not entries:
            return
        bar = self.view.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 1      # else you're reading older ones
        # Not the cursor of the view: that has what the user selected.
        cursor = QTextCursor(self.view.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.beginEditBlock()
        empty = self.view.document().isEmpty()
        for entry in entries:
            style = QTextCharFormat()
            if entry.level >= logging.WARNING:
                style.setForeground(QColor("#c0392b" if entry.level >= logging.ERROR
                                           else "#b9770e"))
            if not empty:
                cursor.insertBlock()
            empty = False
            # One message is one block, so that the limit counts messages.
            cursor.insertText(self._line(entry).replace("\n", "\u2028"), style)
        cursor.endEditBlock()
        if follow:
            self._to_end()

    def _to_end(self) -> None:
        bar = self.view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def text(self) -> str:
        """What is shown now."""
        return "".join(f"{self._line(e)}\n" for e in self.entries if self._wanted(e))

    def _copy(self) -> None:
        """What is selected, or else everything that is shown."""
        selected = self.view.textCursor().selectedText()
        QApplication.clipboard().setText(
            selected.replace("\u2029", "\n").replace("\u2028", "\n") or self.text())

    def _ask_file(self) -> None:
        name, _ = QFileDialog.getSaveFileName(
            self, tr("Save as…"), str(Path.home() / "dcache-sync.log"))
        if name:
            self.save(Path(name))

    def save(self, path: Path) -> None:
        try:
            path.write_text(self.text(), encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "dcache-sync", str(exc))
