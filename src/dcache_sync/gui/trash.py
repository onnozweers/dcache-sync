"""The window for emptying the trash of a folder."""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QLabel, QVBoxLayout, QWidget,
)

from dcache_sync import trash
from dcache_sync.config import Config
from dcache_sync.errors import Stopped
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.jobs import Job
from dcache_sync.gui.login import error_text
from dcache_sync.gui.texts import tr
from dcache_sync.progress import format_size


class TrashDialog(QDialog):
    def __init__(self, parent: Optional[QWidget], folder: Folder, connect: Callable) -> None:
        super().__init__(parent)
        self.folder, self._connect = folder, connect
        self.setWindowTitle(tr("Empty trash"))
        self.setMinimumWidth(460)
        self._job: Optional[Job] = None
        self._remote = None
        self._closed = False
        self._deleted = self._total = 0
        #: What was found: this, and nothing else, is deleted.
        self._in_dcache = self._on_computer = trash.Found()
        name = QLabel(tr("Deleted files of {folder}:", folder=folder.name))
        self.in_dcache = QCheckBox()
        self.on_computer = QCheckBox()
        self.note = QLabel()
        self.message = QLabel()
        for label in (name, self.note, self.message):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.empty_button = self.buttons.addButton(
            tr("Delete permanently"), QDialogButtonBox.ButtonRole.DestructiveRole)
        self.empty_button.setAutoDefault(False)          # not with Enter
        self.empty_button.clicked.connect(self._empty)
        self.buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        for widget in (name, self.in_dcache, self.on_computer, self.note, self.message,
                       self.buttons):
            layout.addWidget(widget)
        for box in (self.in_dcache, self.on_computer):
            box.toggled.connect(self._update_button)
        self._timer = QTimer(self, interval=500)
        self._timer.timeout.connect(self._show_progress)
        self.finished.connect(self._stop)
        self._look()

    def _start(self, work: Callable, done: Callable) -> None:
        self._update_button()
        self._job = Job(work, done, self._on_failed)

    def _with_remote(self, work: Callable):
        """In another thread."""
        remote = self._connect(Config.load(self.folder.root))
        self._remote = remote
        try:
            if self._closed:
                raise Stopped()
            return work(remote)
        finally:
            self._remote = None
            remote.close()

    def _stop(self) -> None:
        self._closed = True
        self._timer.stop()
        if self._job is not None:
            self._job.forget()
        remote = self._remote
        if remote is not None:
            remote.cancelled.set()           # what was deleted, stays deleted

    # ---- looking ----

    def _look(self) -> None:
        for box, text in ((self.in_dcache, tr("In dCache")),
                          (self.on_computer, tr("On this computer"))):
            box.setText(text)
            box.setChecked(False)
            box.setEnabled(False)
        self.message.setText(tr("Looking in the trash…"))
        root = self.folder.root

        def work():
            own = Config.load(root).remote_trash
            local = trash.look_on_computer(root)
            try:
                return own, local, self._with_remote(trash.look_in_dcache), None
            except Exception as exc:         # the local trash can still be emptied
                return own, local, trash.Found(), exc
        self._start(work, self._on_found)

    def _on_found(self, result: tuple) -> None:
        own, self._on_computer, self._in_dcache, problem = result
        self._job = None
        for box, name, found in (
                (self.in_dcache, tr("In dCache"), self._in_dcache),
                (self.on_computer, tr("On this computer"), self._on_computer)):
            box.setText(tr("{where}: {files}, {size}", where=name,
                           files=tr("%n file(s)", len(found.files)), size=format_size(found.size))
                        if found.files else tr("{where}: empty", where=name))
            box.setEnabled(bool(found.files))
            box.setChecked(bool(found.files))
        if problem is not None:
            self.in_dcache.setText(tr("In dCache: not known"))
            self.message.setText(error_text(problem))
        elif self._in_dcache.files or self._on_computer.files:
            self.message.setText(tr("This can't be undone."))
        else:
            self.message.setText(tr("There is nothing to delete."))
        self.note.setText(tr("Files in your own trash folder '{path}' in dCache are not deleted "
                             "here.", path=own) if own else "")
        self.note.setVisible(bool(own))
        self._update_button()

    def _update_button(self) -> None:
        self.empty_button.setEnabled(
            self._job is None and (self.in_dcache.isChecked() or self.on_computer.isChecked()))

    # ---- emptying ----

    def _empty(self) -> None:
        remote_too, local_too = self.in_dcache.isChecked(), self.on_computer.isChecked()
        in_dcache, on_computer = self._in_dcache, self._on_computer
        self._deleted = 0
        self._total = (len(in_dcache.files) * remote_too + len(on_computer.files) * local_too)
        for box in (self.in_dcache, self.on_computer):
            box.setEnabled(False)

        def count() -> None:
            self._deleted += 1               # it's only for showing

        def work():
            results = []
            if local_too:
                results.append(trash.empty_on_computer(on_computer, count))
            if remote_too:
                results.append(self._with_remote(
                    lambda remote: trash.empty_in_dcache(remote, in_dcache, count)))
            return results
        self._job = Job(work, self._on_emptied, self._on_emptying_failed,
                        clean_up=self.folder.trash_emptied)      # closed meanwhile
        self._update_button()
        self._show_progress()
        self._timer.start()

    def _show_progress(self) -> None:
        self.message.setText(tr("Deleting: {number} of {total}",
                                number=f"{min(self._deleted, self._total):,}",
                                total=f"{self._total:,}"))

    def _on_emptied(self, results: list) -> None:
        self.folder.trash_emptied()
        self._timer.stop()
        self._job = None
        for box in (self.in_dcache, self.on_computer):
            box.setChecked(False)
        failed = sum(r.failed for r in results)
        text = tr("%n file(s) deleted.", sum(r.deleted for r in results))
        if failed:
            text += " " + tr("%n file(s) could not be deleted: {reason}", failed,
                             reason=next(r.message for r in results if r.failed))
        self.message.setText(text)
        self._update_button()

    def _on_emptying_failed(self, exc: Exception) -> None:
        self.folder.trash_emptied()          # some of it may be gone
        self._on_failed(exc)

    def _on_failed(self, exc: Exception) -> None:
        self._timer.stop()
        self._job = None
        for box in (self.in_dcache, self.on_computer):
            box.setChecked(False)
        self.message.setText(error_text(exc))
        self._update_button()
