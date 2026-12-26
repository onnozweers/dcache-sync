"""The window, with its Status tab."""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QPalette
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QTabWidget, QVBoxLayout, QWidget,
)

from dcache_sync.gui import texts
from dcache_sync.gui.activity import ActivityTab
from dcache_sync.gui.deletes import DeletesDialog, confirm
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.icons import status_icon
from dcache_sync.gui.texts import tr
from dcache_sync.status import MassDelete, Phase

#: Finish the current files without asking if it takes at most this many seconds.
DONT_ASK = 5


class FolderCard(QFrame):
    """One folder in the Status tab."""

    pause_clicked = Signal()
    #: Show which files are not synced.
    problems_wanted = Signal()

    def __init__(self, folder: Folder) -> None:
        super().__init__()
        self.folder = folder
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.icon = QLabel()
        self.name = QLabel()
        font = self.name.font()
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() * 1.15)
        self.name.setFont(font)
        self.remote = QLabel()
        self.title = QLabel()
        self.details = QLabel()
        for label in (self.name, self.remote, self.title, self.details):
            # An error message or a file name is not markup.
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setWordWrap(True)
        palette = self.remote.palette()      # less prominent
        palette.setColor(QPalette.ColorRole.WindowText,
                         palette.color(QPalette.ColorRole.PlaceholderText))
        self.remote.setPalette(palette)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setRange(0, 1000)
        self.open_button = QPushButton(tr("Open folder"))
        self.open_button.clicked.connect(folder.open)
        self.pause_button = QPushButton()
        self.pause_button.clicked.connect(self.pause_clicked)
        self.stop_button = QPushButton(tr("Stop now"))
        self.stop_button.clicked.connect(folder.stop_now)
        self.show_button = QPushButton(tr("Show files"))
        self.show_button.clicked.connect(self._show_files)
        # Only when many files would be deleted.
        self.restore_button = QPushButton(tr("Restore them"))
        self.restore_button.clicked.connect(self._restore)
        self.delete_button = QPushButton(tr("Delete them"))
        self.delete_button.clicked.connect(self._delete)
        #: Open windows about those files.
        self.dialog: Optional[DeletesDialog] = None
        self.box: Optional[QMessageBox] = None

        text = QVBoxLayout()
        text.addWidget(self.name)
        text.addWidget(self.remote)
        text.addSpacing(6)
        text.addWidget(self.title)
        text.addWidget(self.bar)
        text.addWidget(self.details)
        buttons = QHBoxLayout()
        buttons.addWidget(self.open_button)
        buttons.addWidget(self.pause_button)
        buttons.addWidget(self.stop_button)
        buttons.addWidget(self.show_button)
        buttons.addWidget(self.restore_button)
        buttons.addWidget(self.delete_button)
        buttons.addStretch()
        text.addSpacing(6)
        text.addLayout(buttons)
        layout = QHBoxLayout(self)
        layout.addWidget(self.icon, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addSpacing(8)
        layout.addLayout(text, stretch=1)
        folder.changed.connect(self.refresh)
        self.refresh()

    # ---- many deletions ----

    def _show_files(self) -> None:
        question = self.folder.status.question
        if question is None:
            self.problems_wanted.emit()
            return
        self._close_dialogs()
        dialog = self.dialog = DeletesDialog(self.window(), self.folder, question)
        dialog.delete_clicked.connect(lambda: self._delete(question=question))
        dialog.restore_clicked.connect(lambda: self._restore(question=question))
        dialog.finished.connect(dialog.deleteLater)
        dialog.finished.connect(lambda _: self._forget("dialog", dialog))
        dialog.open()

    # The question as it was shown: if it's about more files by now, those are
    # not covered by the answer, and there will be a new question.
    def _delete(self, _checked: bool = False, question: Optional[MassDelete] = None) -> None:
        question = question or self.folder.status.question
        if question is None:
            return
        box = self.box = confirm(self.dialog or self.window(), self.folder, question,
                                 lambda: self._answer(question, True))
        if box is not None:
            box.finished.connect(lambda _: self._forget("box", box))

    def _restore(self, _checked: bool = False, question: Optional[MassDelete] = None) -> None:
        question = question or self.folder.status.question
        if question is not None:
            self._answer(question, False)

    def _answer(self, question: MassDelete, delete: bool) -> None:
        self.folder.answer(question, delete)
        if self.dialog is not None:
            self.dialog.accept()

    def _forget(self, name: str, dialog: QWidget) -> None:
        if getattr(self, name) is dialog:
            setattr(self, name, None)

    def _close_dialogs(self) -> None:
        for dialog in (self.box, self.dialog):
            if dialog is not None:
                dialog.reject()

    # ---- showing ----

    def refresh(self) -> None:
        folder, status, progress = self.folder, self.folder.status, self.folder.progress
        finishing = folder.finishing
        self.icon.setPixmap(status_icon(status).pixmap(48, 48))
        self.name.setText(str(folder.root))
        self.remote.setText(tr("dCache: {path}", path=folder.remote_root))
        self.title.setText(texts.title(status, finishing))
        details = texts.details(status, progress, finishing)
        self.details.setText(details)
        self.details.setVisible(bool(details))
        # Not when the total isn't known: Qt's bar for that looks like 100%.
        known = (status.phase in (Phase.SCANNING, Phase.SYNCING)
                 and progress is not None and bool(progress.total_size))
        self.bar.setVisible(known)
        if known:
            self.bar.setValue(int(1000 * progress.size / progress.total_size))
        self.pause_button.setText(tr("Resume") if folder.paused else tr("Pause"))
        self.pause_button.setEnabled(status.phase is not Phase.STOPPED)
        self.stop_button.setVisible(finishing)
        asking = status.phase is Phase.CONFIRM and status.question is not None
        self.show_button.setVisible(
            asking or status.phase is Phase.IDLE and bool(status.problems))
        for button in (self.restore_button, self.delete_button):
            button.setVisible(asking)
            button.setEnabled(folder.answered is None)
        if status.phase in (Phase.SYNCING, Phase.IDLE, Phase.STOPPED):
            self._close_dialogs()            # it has been solved in another way


class Window(QTabWidget):
    #: The user closes the window while there is no tray icon.
    quit_wanted = Signal()

    def __init__(self, folders: list[Folder], has_tray: bool) -> None:
        super().__init__()
        self.has_tray = has_tray
        self.setWindowTitle("dcache-sync")
        self.resize(720, 420)
        self.cards = [FolderCard(f) for f in folders]
        page = QWidget()
        column = QVBoxLayout(page)
        for card in self.cards:
            column.addWidget(card)
        if not folders:
            hint = QLabel(tr(
                "There is no folder to sync yet. Set one up in a terminal:\n\n"
                "    dcache-sync init <local folder> <dCache folder>\n\n"
                "Then start this program with that folder:\n\n"
                "    dcache-sync-gui <local folder>"))
            hint.setTextFormat(Qt.TextFormat.PlainText)
            hint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            column.addWidget(hint)
        column.addStretch()
        scroll = QScrollArea()
        scroll.setWidget(page)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.addTab(scroll, tr("Status"))
        self.activity = ActivityTab(folders)
        self.addTab(self.activity, tr("Activity"))
        for card in self.cards:
            card.problems_wanted.connect(self.show_activity)

    def show_activity(self) -> None:
        self.setCurrentWidget(self.activity)

    def bring_up(self) -> None:
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event: QCloseEvent) -> None:
        event.ignore()
        if self.has_tray:
            self.hide()                      # syncing goes on
        else:
            self.quit_wanted.emit()


def ask_finish(parent: Optional[QWidget], folders: list[Folder], proceed: Callable[[bool], None],
               ) -> Optional[QMessageBox]:
    """Ask whether to finish the files that are being transferred, and call
    ``proceed`` with the answer. Doesn't ask if that makes little difference.
    Returns the question, if there is one."""

    def left() -> tuple[int, Optional[float]]:
        progress = [f.progress for f in folders if f.busy_files and f.progress]
        times = [p.busy_seconds_left for p in progress]
        known = [t for t in times if t is not None]
        return (sum(p.busy_files for p in progress),
                max(known) if len(known) == len(times) and known else None)

    files, seconds = left()
    if not files or (seconds is not None and seconds <= DONT_ASK):
        proceed(bool(files))
        return None
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle("dcache-sync")
    box.setText(tr("Finish the current files first?"))
    box.setInformativeText(tr(
        "No new files are started. If you stop now, the current files start again "
        "from the beginning next time."))
    finish = box.addButton("", QMessageBox.ButtonRole.AcceptRole)
    now = box.addButton(tr("Stop now"), QMessageBox.ButtonRole.DestructiveRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(finish)
    box.setEscapeButton(cancel)

    def update() -> None:
        files, seconds = left()
        if seconds is None:
            finish.setText(tr("Finish %n file(s)", files))
        else:
            finish.setText(tr("Finish %n file(s) (about {time})", files,
                              time=texts.duration(seconds)))

    def done() -> None:
        timer.stop()
        clicked = box.clickedButton()
        if clicked in (finish, now):
            proceed(clicked is finish)
        box.deleteLater()
    timer = QTimer(box, interval=1000)
    timer.timeout.connect(update)
    timer.start()
    update()
    box.finished.connect(done)
    box.open()                               # doesn't block
    return box
