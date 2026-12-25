"""The window, with for now only the Status tab."""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices, QPalette
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QTabWidget, QVBoxLayout, QWidget,
)

from dcache_sync.gui import texts
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.icons import status_icon
from dcache_sync.gui.texts import tr
from dcache_sync.status import Phase

#: Finish the current files without asking if it takes at most this many seconds.
DONT_ASK = 5


class FolderCard(QFrame):
    """One folder in the Status tab."""

    pause_clicked = Signal()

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
        self.open_button.clicked.connect(self._open)
        self.pause_button = QPushButton()
        self.pause_button.clicked.connect(self.pause_clicked)
        self.stop_button = QPushButton(tr("Stop now"))
        self.stop_button.clicked.connect(folder.stop_now)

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
        buttons.addStretch()
        text.addSpacing(6)
        text.addLayout(buttons)
        layout = QHBoxLayout(self)
        layout.addWidget(self.icon, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addSpacing(8)
        layout.addLayout(text, stretch=1)
        folder.changed.connect(self.refresh)
        self.refresh()

    def _open(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.folder.root)))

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


class Window(QTabWidget):
    #: The user closes the window while there is no tray icon.
    quit_wanted = Signal()

    def __init__(self, folders: list[Folder], has_tray: bool) -> None:
        super().__init__()
        self.has_tray = has_tray
        self.setWindowTitle("dcache-sync")
        self.resize(620, 340)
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
