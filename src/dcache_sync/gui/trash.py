"""The window with the trash of a folder: to restore files, or to empty it."""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QVBoxLayout, QWidget,
)

from dcache_sync import trash
from dcache_sync.config import Config
from dcache_sync.errors import Stopped
from dcache_sync.gui.activity import Row, Rows, make_list
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.jobs import Job
from dcache_sync.gui.login import error_text
from dcache_sync.gui.texts import tr
from dcache_sync.progress import format_size
from dcache_sync.status import Trash
from dcache_sync.trash import Found, Item


def amount(items: list[Item]) -> str:
    return tr("%n file(s), {size}", len(items), size=format_size(sum(i.size for i in items)))


class TrashDialog(QDialog):
    def __init__(self, parent: Optional[QWidget], folder: Folder, connect: Callable) -> None:
        super().__init__(parent)
        self.folder, self._connect = folder, connect
        self.setWindowTitle(tr("Trash of {folder}", folder=folder.name))
        self.resize(760, 460)
        self._job: Optional[Job] = None
        self._remote = None
        self._closed = False
        self._done = self._total = 0
        self._doing = ""
        #: What happened last.
        self._said = ""
        #: What was found: this, and nothing else, is deleted.
        self._in_dcache = self._on_computer = Found()
        self._shown: list[Item] = []
        self.box: Optional[QMessageBox] = None

        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Search"))
        self.search.setClearButtonEnabled(True)
        self.where = QComboBox()
        self.where.addItems([tr("In dCache and on this computer"), tr("In dCache"),
                             tr("On this computer")])
        self.model = Rows([tr("File"), tr("Deleted"), tr("Size"), tr("Trash")])
        self.view = make_list(self.model, [0, 100, 90, 140], 0)
        self.note = QLabel()
        self.message = QLabel()
        for label in (self.note, self.message):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.restore_button = buttons.addButton(
            tr("Restore"), QDialogButtonBox.ButtonRole.ActionRole)
        self.delete_button = buttons.addButton(
            tr("Empty trash…"), QDialogButtonBox.ButtonRole.DestructiveRole)
        for button in (self.restore_button, self.delete_button):
            button.setAutoDefault(False)     # not with Enter
        self.restore_button.clicked.connect(self._restore)
        self.delete_button.clicked.connect(self._ask_delete)
        buttons.rejected.connect(self.reject)
        top = QHBoxLayout()
        top.addWidget(self.search, stretch=1)
        top.addWidget(self.where)
        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.view)
        for widget in (self.note, self.message, buttons):
            layout.addWidget(widget)
        self.search.textChanged.connect(self._show)
        self.where.currentIndexChanged.connect(self._show)
        self.view.selectionModel().selectionChanged.connect(self._update)
        self._timer = QTimer(self, interval=500)
        self._timer.timeout.connect(self._show_progress)
        self.finished.connect(self._stop)
        self._look()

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
            remote.cancelled.set()           # what is done, stays done

    # ---- looking ----

    def _look(self, before: str = "") -> None:
        """``before`` is what to say about what was done just now."""
        self.message.setText(" ".join(filter(None, (before, tr("Looking in the trash…")))))
        root = self.folder.root

        def work():
            own = Config.load(root).remote_trash
            local = trash.look_on_computer(root)
            try:
                return own, local, self._with_remote(trash.look_in_dcache), None
            except Exception as exc:         # there is still the local trash
                return own, local, Found(), exc
        self._job = Job(work, lambda result: self._on_found(result, before), self._on_failed)
        self._update()

    def _on_found(self, result: tuple, before: str) -> None:
        own, self._on_computer, self._in_dcache, problem = result
        self._job = None
        if problem is not None:
            before = " ".join(filter(None, (
                before, tr("The trash in dCache is not known: {reason}",
                           reason=error_text(problem)))))
        else:
            self.folder.trash_seen(Trash(len(self._in_dcache.items), self._in_dcache.size))
        self._said = before
        self.note.setText(tr("Files in your own trash folder '{path}' in dCache are not shown "
                             "here.", path=own) if own else "")
        self.note.setVisible(bool(own))
        self._show()

    def _show(self, *_args) -> None:
        """Make the list."""
        words = self.search.text().lower().split()
        items = [*(self._in_dcache.items if self.where.currentIndex() != 2 else []),
                 *(self._on_computer.items if self.where.currentIndex() != 1 else [])]
        items.sort(key=lambda item: item.day, reverse=True)
        self._shown = [i for i in items if all(word in i.name.lower() for word in words)]
        names = {True: tr("In dCache"), False: tr("On this computer")}
        self.model.replace([
            Row((i.name, i.day, format_size(i.size), names[i.in_dcache]),
                self.folder.root / i.name) for i in self._shown])
        self._update()

    @property
    def selected(self) -> list[Item]:
        return [self._shown[index.row()] for index in self.view.selectionModel().selectedRows()]

    def _update(self, *_args) -> None:
        free, selected = self._job is None, self.selected
        self.view.setEnabled(free)
        self.restore_button.setEnabled(free and bool(selected))
        self.delete_button.setEnabled(free and bool(self._shown))
        everything = len(self._shown) == len(self._in_dcache.items) + len(self._on_computer.items)
        self.delete_button.setText(
            tr("Delete selected…") if selected else tr("Empty trash…") if everything
            else tr("Delete all shown…"))
        if free and not self._timer.isActive():
            parts = [self._said, tr("Selected: {amount}", amount=amount(selected)) if selected
                     else tr("{amount}. Select files to restore them.", amount=amount(self._shown))
                     if self._shown else tr("There are no files here.")]
            self.message.setText("\n".join(filter(None, parts)))

    # ---- restoring and deleting ----

    def _restore(self) -> None:
        self._carry_out(self.selected, tr("Restoring"), True)

    def _ask_delete(self) -> None:
        items = self.selected or list(self._shown)
        if not items:
            return
        box = self.box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("dcache-sync")
        box.setText(tr("Delete %n file(s) permanently?", len(items)))
        lines = [tr("{where}: {amount}", where=name, amount=amount(part)) for name, part in (
            (tr("In dCache"), [i for i in items if i.in_dcache]),
            (tr("On this computer"), [i for i in items if not i.in_dcache])) if part]
        box.setInformativeText("\n".join([*lines, tr("This can't be undone.")]))
        delete = box.addButton(tr("Delete"), QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)

        def done() -> None:
            if box.clickedButton() is delete:
                self._carry_out(items, tr("Deleting"), False)
            self.box = None
            box.deleteLater()
        box.finished.connect(done)
        box.open()                           # doesn't block

    def _carry_out(self, items: list[Item], doing: str, restore: bool) -> None:
        if not items or self._job is not None:
            return
        self._doing, self._done, self._total = doing, 0, len(items)
        root, folder = self.folder.root, self.folder
        in_dcache = [i for i in items if i.in_dcache]
        local = [i for i in items if not i.in_dcache]

        def part(chosen: list[Item], found: Found) -> Found:
            """If it's everything, also the folders that were empty already."""
            return Found(chosen, found.folders if len(chosen) == len(found.items) else [])
        in_dcache_part = part(in_dcache, self._in_dcache)
        local_part = part(local, self._on_computer)

        def count() -> None:
            self._done += 1                  # it's only for showing

        def work():
            results = []
            if local:
                results.append(trash.restore_on_computer(root, local, count) if restore
                               else trash.empty_on_computer(root, local_part, count))
            if in_dcache:
                results.append(self._with_remote(
                    lambda remote: trash.restore_in_dcache(remote, in_dcache, count) if restore
                    else trash.empty_in_dcache(remote, in_dcache_part, count)))
            return results

        def done(results: list) -> None:
            folder.trash_changed(restore)
            self._timer.stop()
            text = (tr("%n file(s) restored.", sum(r.done for r in results)) if restore
                    else tr("%n file(s) deleted.", sum(r.done for r in results)))
            failed = sum(r.failed for r in results)
            if failed:
                text += " " + tr("%n file(s) failed: {reason}", failed,
                                 reason=next(r.message for r in results if r.failed))
            self._look(text)

        def failed(exc: Exception) -> None:
            folder.trash_changed(restore)    # some of it may be done
            self._timer.stop()
            self._look(error_text(exc))
        self._job = Job(work, done, failed,
                        clean_up=lambda: folder.trash_changed(restore))     # closed meanwhile
        self._timer.start()
        self._update()
        self._show_progress()

    def _show_progress(self) -> None:
        self.message.setText(tr("{doing}: {number} of {total}", doing=self._doing,
                                number=f"{min(self._done, self._total):,}",
                                total=f"{self._total:,}"))

    def _on_failed(self, exc: Exception) -> None:
        self._job = None
        self._said = error_text(exc)
        self._update()
