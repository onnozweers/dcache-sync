"""The question whether many files may really be deleted."""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QLabel, QMessageBox, QVBoxLayout, QWidget,
)

from dcache_sync.gui import texts
from dcache_sync.gui.activity import Row, Rows, make_list
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.texts import tr
from dcache_sync.status import MassDelete


def confirm(parent: Optional[QWidget], folder: Folder, question: MassDelete,
            proceed: Callable[[], None]) -> Optional[QMessageBox]:
    """Ask again if it can't be undone, and call ``proceed`` if it's all right.
    Returns the question, if there is one."""
    if not question.in_dcache or folder.remote_trash:
        proceed()                            # everything goes to a trash folder
        return None
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("dcache-sync")
    box.setText(tr("Delete %n file(s) in dCache?", len(question.in_dcache)))
    box.setInformativeText(tr("This can't be undone."))
    delete = box.addButton(tr("Delete"), QMessageBox.ButtonRole.DestructiveRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)

    def done() -> None:
        if box.clickedButton() is delete:
            proceed()
        box.deleteLater()
    box.finished.connect(done)
    box.open()                               # doesn't block
    return box


class DeletesDialog(QDialog):
    """Shows which files it is about."""

    delete_clicked = Signal()
    restore_clicked = Signal()

    def __init__(self, parent: Optional[QWidget], folder: Folder, question: MassDelete) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Files that would be deleted"))
        self.resize(640, 400)
        rows = [Row((path, tr("in dCache")), folder.root / path) for path in question.in_dcache]
        rows += [Row((path, tr("on this computer")), folder.root / path)
                 for path in question.locally]
        self.model = Rows([tr("File"), tr("Would be deleted")], rows)
        text = QLabel(texts.many_deletes(question))
        text.setTextFormat(Qt.TextFormat.PlainText)
        text.setWordWrap(True)
        buttons = QDialogButtonBox()
        self.delete_button = buttons.addButton(
            tr("Delete them"), QDialogButtonBox.ButtonRole.DestructiveRole)
        self.restore_button = buttons.addButton(
            tr("Restore them"), QDialogButtonBox.ButtonRole.ActionRole)
        close = buttons.addButton(QDialogButtonBox.StandardButton.Close)
        for button in (self.delete_button, self.restore_button):
            button.setAutoDefault(False)     # Enter must not delete anything
        close.setDefault(True)
        close.setFocus()
        self.delete_button.clicked.connect(self.delete_clicked)
        self.restore_button.clicked.connect(self.restore_clicked)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(text)
        layout.addWidget(make_list(self.model, [0, 150], 0))
        layout.addWidget(buttons)
