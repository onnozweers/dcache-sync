"""Choosing a folder in dCache by looking around, like a file dialog."""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QInputDialog, QLabel, QListWidget, QPushButton, QStyle, QVBoxLayout,
    QWidget,
)

from dcache_sync import setup
from dcache_sync.config import Config
from dcache_sync.gui.jobs import Job
from dcache_sync.gui.login import error_text
from dcache_sync.gui.texts import tr


def join(folder: str, name: str) -> str:
    return f"{folder.rstrip('/')}/{name}"


class RemoteChooser(QDialog):
    """After accepting, ``chosen`` is the folder, and ``new`` tells whether it
    still has to be made. Nothing is changed in dCache here."""

    def __init__(self, parent: Optional[QWidget], connect: Callable, config: Config,
                 start: str = "") -> None:
        """Starts in ``start``, or else in the home directory of the user."""
        super().__init__(parent)
        self._connect, self._config = connect, config
        self._root_allowed = setup.whole_dcache_allowed(config)
        self._job: Optional[Job] = None
        self.path = self.home = self.chosen = ""
        self.new = False
        self.setWindowTitle(tr("Choose a folder in dCache"))
        self.resize(520, 420)
        style = self.style()
        self.up_button = QPushButton(
            style.standardIcon(QStyle.StandardPixmap.SP_FileDialogToParent), tr("Up"))
        self.up_button.clicked.connect(lambda: self.open(setup.parent(self.path)))
        self.home_button = QPushButton(
            style.standardIcon(QStyle.StandardPixmap.SP_DirHomeIcon), tr("Home"))
        self.home_button.clicked.connect(lambda: self.open(self.home))
        self.where, self.message = QLabel(), QLabel()
        for label in (self.where, self.message):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
        self._icon = style.standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self.list = QListWidget()
        self.list.itemActivated.connect(lambda item: self.open(join(self.path, item.text())))
        self.list.itemSelectionChanged.connect(self._refresh)
        self.new_button = QPushButton(tr("New folder…"))
        self.new_button.clicked.connect(self._new_folder)
        cancel = QPushButton(tr("Cancel"))
        cancel.clicked.connect(self.reject)
        self.choose_button = QPushButton(tr("Choose"))
        self.choose_button.clicked.connect(lambda: self._choose(self.target))
        top, bottom = QHBoxLayout(), QHBoxLayout()
        top.addWidget(self.up_button)
        top.addWidget(self.home_button)
        top.addWidget(self.where, stretch=1)
        bottom.addWidget(self.new_button)
        bottom.addStretch()
        bottom.addWidget(cancel)
        bottom.addWidget(self.choose_button)
        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.list)
        layout.addWidget(self.message)
        layout.addLayout(bottom)
        # Enter opens a folder in the list; it must not press a button as well.
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self._load(lambda: setup.start_browsing(config, connect, start))

    @property
    def target(self) -> str:
        """The selected folder, or else the one we're in."""
        items = self.list.selectedItems()
        return join(self.path, items[0].text()) if items else self.path

    def open(self, path: str) -> None:
        self._load(lambda: (path, setup.browse(self._config, self._connect, path), self.home))

    def _load(self, work: Callable[[], tuple[str, list[str], str]]) -> None:
        if self._job is not None:
            self._job.forget()
        self._job = Job(work, self._show, self._failed)
        self.message.setText(tr("Loading…"))
        self._refresh()

    def _show(self, found: tuple[str, list[str], str]) -> None:
        self._job = None
        self.path, names, self.home = found
        self.where.setText(self.path)
        self.list.clear()
        for name in names:
            self.list.addItem(name)
            self.list.item(self.list.count() - 1).setIcon(self._icon)
        self.list.setFocus()
        self._refresh()

    def _failed(self, exc: Exception) -> None:
        self._job = None                     # we stay where we were
        self._refresh()
        self.message.setText(error_text(exc))

    def _refresh(self) -> None:
        ready = self._job is None and bool(self.path)
        self.list.setEnabled(ready)
        self.up_button.setEnabled(ready and self.path != "/")
        self.home_button.setEnabled(ready and bool(self.home) and self.path != self.home)
        self.new_button.setEnabled(ready)
        allowed = self.target != "/" or self._root_allowed
        self.choose_button.setEnabled(ready and allowed)
        if ready:
            self.message.setText(tr("Folder to sync: {path}", path=self.target)
                                 if allowed else "")

    def _new_folder(self) -> None:
        name, ok = QInputDialog.getText(
            self, tr("New folder"), tr("Name of the new folder in {path}:", path=self.path))
        if ok:
            self.make(name)

    def make(self, name: str) -> None:
        name = name.strip()
        if not name or "/" in name or name in (".", ".."):
            self.message.setText(tr("That can't be the name of a folder."))
            return
        existing = {self.list.item(i).text() for i in range(self.list.count())}
        self._choose(join(self.path, name), new=name not in existing)

    def _choose(self, path: str, new: bool = False) -> None:
        self.chosen, self.new = path, new
        self.accept()

    def done(self, result: int) -> None:
        if self._job is not None:
            self._job.forget()
        super().done(result)
