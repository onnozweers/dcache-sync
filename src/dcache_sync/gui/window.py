"""The window, and its Status tab."""

from __future__ import annotations

import time
from html import escape
from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QPalette
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QMenu, QMessageBox, QProgressBar, QPushButton,
    QScrollArea, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from dcache_sync.gui import texts
from dcache_sync.gui.activity import ActivityTab
from dcache_sync.gui.deletes import DeletesDialog, confirm
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.icons import status_icon
from dcache_sync.gui.log import LogTab
from dcache_sync.gui.paste import PasteDialog
from dcache_sync.gui.settings import SettingsTab
from dcache_sync.gui.texts import tr
from dcache_sync.gui.trash import TrashDialog
from dcache_sync.status import MassDelete, Phase

#: Finish the current files without asking if it takes at most this many seconds.
DONT_ASK = 5

#: Milliseconds before "Log in…" can be clicked again.
LOGIN_PAUSE = 15_000


class FolderCard(QFrame):
    """One folder in the Status tab."""

    pause_clicked = Signal()
    #: Show which files are not synced.
    problems_wanted = Signal()
    settings_wanted = Signal()
    log_wanted = Signal()
    trash_wanted = Signal()
    remove_wanted = Signal()
    clicked = Signal()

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
        #: How many files and folders there are, when it is up to date.
        self.contents = QLabel()
        #: How much more fits in dCache, and what is in the trash there.
        self.space = QLabel()
        self.details = QLabel()
        #: Until when the macaroon is valid, if there is one.
        self.macaroon = QLabel()
        for label in (self.name, self.remote, self.title, self.contents, self.space,
                      self.details, self.macaroon):
            # An error message or a file name is not markup.
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setWordWrap(True)
        self.space.setTextFormat(Qt.TextFormat.RichText)         # with a link
        self.space.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.space.linkActivated.connect(lambda _: self.trash_wanted.emit())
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
        self.macaroon_button = QPushButton(tr("New macaroon…"))
        self.macaroon_button.clicked.connect(self._new_macaroon)
        self.login_button = QPushButton(tr("Log in…"))
        self.login_button.clicked.connect(self._log_in)
        self.paste_dialog: Optional[PasteDialog] = None
        # Only when many files would be deleted.
        self.restore_button = QPushButton(tr("Restore them"))
        self.restore_button.clicked.connect(self._restore)
        self.delete_button = QPushButton(tr("Delete them"))
        self.delete_button.clicked.connect(self._delete)
        #: Open windows about those files.
        self.dialog: Optional[DeletesDialog] = None
        self.box: Optional[QMessageBox] = None

        self.more_button = QToolButton()
        self.more_button.setText(tr("More"))
        self.more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.more_button)
        menu.addAction(tr("Settings"), self.settings_wanted.emit)
        menu.addAction(tr("Show log"), self.log_wanted.emit)
        self.trash_action = menu.addAction(tr("Trash…"), self.trash_wanted.emit)
        menu.addSeparator()
        self.remove_action = menu.addAction(tr("Stop syncing this folder…"),
                                            self.remove_wanted.emit)
        self.more_button.setMenu(menu)

        text = QVBoxLayout()
        text.addWidget(self.name)
        text.addWidget(self.remote)
        text.addSpacing(6)
        text.addWidget(self.title)
        text.addWidget(self.bar)
        text.addWidget(self.contents)
        text.addWidget(self.space)
        text.addWidget(self.details)
        text.addWidget(self.macaroon)
        buttons = QHBoxLayout()
        buttons.addWidget(self.open_button)
        buttons.addWidget(self.pause_button)
        buttons.addWidget(self.stop_button)
        buttons.addWidget(self.macaroon_button)
        buttons.addWidget(self.login_button)
        buttons.addWidget(self.show_button)
        buttons.addWidget(self.restore_button)
        buttons.addWidget(self.delete_button)
        buttons.addStretch()
        buttons.addWidget(self.more_button)
        text.addSpacing(6)
        text.addLayout(buttons)
        layout = QHBoxLayout(self)
        layout.addWidget(self.icon, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addSpacing(8)
        layout.addLayout(text, stretch=1)
        folder.changed.connect(self.refresh)
        self.refresh()

    def mousePressEvent(self, event) -> None:
        self.clicked.emit()
        super().mousePressEvent(event)

    def _new_macaroon(self) -> None:
        folder = self.folder
        folders = [f for f in (folder.remote_root, folder.remote_trash) if f]
        dialog = self.paste_dialog = PasteDialog(self.window(), folder.use_macaroon,
                                                 tuple(folders))
        dialog.finished.connect(dialog.deleteLater)
        dialog.finished.connect(lambda _: self._forget("paste_dialog", dialog))
        dialog.open()

    def _log_in(self) -> None:
        # It takes some seconds before the agent asks for the password.
        self.login_button.setEnabled(False)
        QTimer.singleShot(LOGIN_PAUSE, self.login_button,
                          lambda: self.login_button.setEnabled(True))
        self.folder.log_in()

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
        contents = texts.contents(status)
        self.contents.setText(contents)
        self.contents.setVisible(bool(contents))
        space = escape(texts.space(status, folder.space))
        trash = escape(texts.trash(status, folder.trash))
        if trash:
            space += (" · " if space else "") + f'<a href="trash">{trash}</a>'
        if space:
            space = escape(tr("In dCache:")) + " " + space
        if space != self.space.text():       # don't disturb a click
            self.space.setText(space)
        self.space.setToolTip("\n".join(filter(None, (
            texts.space_details(folder.space), texts.trash_details(folder.trash)))))
        self.space.setVisible(bool(space))
        # The line about the macaroon says it already.
        details = "" if folder.macaroon_expired else texts.details(status, progress, finishing)
        if folder.waits_for_agent:
            details = texts.waiting_for_agent()
        self.details.setText(details)
        self.details.setVisible(bool(details))
        found, urgent = folder.macaroon, folder.macaroon_warning > 0
        self.macaroon.setVisible(found is not None)
        self.macaroon_button.setVisible(
            found is not None and (urgent or status.phase is Phase.AUTH))
        self.login_button.setVisible(
            status.phase is Phase.AUTH and folder.tokenclient is not None)
        if found is not None:
            self.macaroon.setText(texts.macaroon(found, urgent, time.time()))
        # Not when the total isn't known: Qt's bar for that looks like 100%.
        known = (status.phase in (Phase.SCANNING, Phase.SYNCING)
                 and progress is not None and progress.fraction is not None)
        self.bar.setVisible(known)
        if known:
            self.bar.setValue(int(1000 * progress.fraction))
        self.pause_button.setText(tr("Resume") if folder.paused else tr("Pause"))
        self.pause_button.setEnabled(status.phase is not Phase.STOPPED)
        self.remove_action.setEnabled(status.phase is not Phase.STOPPED)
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
    add_wanted = Signal()
    remove_wanted = Signal(object)           # with a Folder, as the next one
    pause_wanted = Signal(object)

    def __init__(self, has_tray: bool, connect: Callable, log: LogTab) -> None:
        super().__init__()
        self.has_tray = has_tray
        self._connect = connect
        self.trash_dialog: Optional[TrashDialog] = None
        self.setWindowTitle("dcache-sync")
        self.resize(760, 520)
        self.cards: list[FolderCard] = []
        page = QWidget()
        self._column = QVBoxLayout(page)
        self.hint = QLabel(tr("There is no folder to sync yet."))
        self._column.addWidget(self.hint)
        self.add_button = QPushButton(tr("Add folder…"))
        self.add_button.clicked.connect(self.add_wanted)
        row = QHBoxLayout()
        row.addWidget(self.add_button)
        row.addStretch()
        self._column.addLayout(row)
        self._column.addStretch()
        self.status = QScrollArea()
        self.status.setWidget(page)
        self.status.setWidgetResizable(True)
        self.status.setFrameShape(QFrame.Shape.NoFrame)
        self.activity = ActivityTab()
        self.settings = SettingsTab(connect)
        self.log = log
        self.addTab(self.status, tr("Status"))
        self.addTab(self.activity, tr("Activity"))
        self.addTab(self.settings, tr("Settings"))
        self.addTab(self.log, tr("Log"))
        #: Which folder the other tabs are about. Status always shows all.
        self.chooser = QComboBox()
        self.chooser.addItem(tr("All folders"), None)
        self.chooser.currentIndexChanged.connect(self._on_chosen)
        self.setCornerWidget(self.chooser)
        self.currentChanged.connect(lambda _: self._show_chooser())
        self._show_chooser()

    # ---- folders ----

    @property
    def folders(self) -> list[Folder]:
        return [card.folder for card in self.cards]

    @property
    def chosen(self) -> Optional[Folder]:
        """None: all."""
        index = self.chooser.currentIndex() - 1
        return self.cards[index].folder if index >= 0 else None

    def add_folder(self, folder: Folder) -> None:
        card = FolderCard(folder)
        self.cards.append(card)
        self._column.insertWidget(len(self.cards), card)      # after the hint
        card.pause_clicked.connect(lambda: self.pause_wanted.emit(folder))
        card.remove_wanted.connect(lambda: self.remove_wanted.emit(folder))
        card.trash_wanted.connect(lambda: self.show_trash(folder))
        card.clicked.connect(lambda: self.choose(folder))
        for signal, tab in ((card.problems_wanted, self.activity),
                            (card.settings_wanted, self.settings), (card.log_wanted, self.log)):
            signal.connect(lambda tab=tab: self.show_tab(tab, folder))
        self.activity.add(folder)
        self.settings.folders.add(folder)
        self.chooser.addItem(folder.name)
        self._folders_changed()

    def remove_folder(self, folder: Folder) -> None:
        if self.chosen is folder:
            self.choose(None)
        index = self.folders.index(folder)
        card = self.cards.pop(index)
        self._column.removeWidget(card)
        card.hide()
        card.deleteLater()
        self.activity.remove(folder)
        self.settings.folders.remove(folder)
        self.chooser.removeItem(index + 1)
        self._folders_changed()

    def _folders_changed(self) -> None:
        self.hint.setVisible(not self.cards)
        self._show_chooser()
        self._on_chosen()

    def _show_chooser(self) -> None:
        self.chooser.setVisible(len(self.cards) > 1 and self.currentWidget() is not self.status)

    def _on_chosen(self, _index: int = 0) -> None:
        folder = self.chosen
        self.activity.show_folder(folder)
        self.log.show_folder(folder.root if folder else None,
                             names=folder is None and len(self.cards) > 1)
        # With one folder, there is nothing to choose.
        self.settings.folders.show_folder(self.folders[0] if len(self.cards) == 1 else folder)

    def choose(self, folder: Optional[Folder]) -> None:
        self.chooser.setCurrentIndex(self.folders.index(folder) + 1 if folder else 0)

    def show_tab(self, tab: QWidget, folder: Optional[Folder] = None) -> None:
        self.choose(folder)
        self.setCurrentWidget(tab)

    def show_trash(self, folder: Folder) -> None:
        dialog = self.trash_dialog = TrashDialog(self, folder, self._connect)
        dialog.finished.connect(dialog.deleteLater)
        dialog.open()

    # ---- the window itself ----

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
    if any(f.progress.kind == "upload" for f in folders if f.busy_files and f.progress):
        then = tr("If you stop now, the current files start again from the beginning next time.")
    else:
        then = tr("If you stop now, large downloads continue where they were next time.")
    box.setInformativeText(tr("No new files are started. {then}", then=then))
    finish = box.addButton("", QMessageBox.ButtonRole.AcceptRole)
    now = box.addButton(tr("Stop now"), QMessageBox.ButtonRole.DestructiveRole)
    # Not "Cancel": that could mean the transfers.
    go_on = box.addButton(tr("Keep syncing"), QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(finish)
    box.setEscapeButton(go_on)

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
