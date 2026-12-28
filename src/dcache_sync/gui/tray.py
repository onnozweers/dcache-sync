"""The tray icon. A left click opens the window on most desktops, but on
others (GNOME) it opens the menu, so the menu has everything."""

from __future__ import annotations

import logging
from typing import Callable, Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from dcache_sync.gui import texts
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.icons import severity, status_icon
from dcache_sync.gui.messages import Messages
from dcache_sync.gui.texts import tr
from dcache_sync.status import Phase, Status

logger = logging.getLogger(__name__)


class Tray(QSystemTrayIcon):
    open_wanted = Signal()
    #: A notification was clicked; whether it's about the Activity tab.
    details_wanted = Signal(bool)
    pause_wanted = Signal()
    quit_wanted = Signal()

    def __init__(self, folders: list[Folder]) -> None:
        super().__init__()
        self.folders = folders
        self.menu = QMenu()
        self.state = self.menu.addAction("")
        self.state.setEnabled(False)
        self.menu.addSeparator()
        self.menu.addAction(tr("Open dcache-sync"), self.open_wanted.emit)
        self.open_folder = self.menu.addAction(tr("Open folder"), self._open_folder)
        self.open_menu = self.menu.addMenu(tr("Open folder"))
        self.pause = self.menu.addAction("", self.pause_wanted.emit)
        self.stop = self.menu.addAction(tr("Stop now"), self._stop_now)
        self.menu.addSeparator()
        self.menu.addAction(tr("Quit"), self.quit_wanted.emit)
        self.setContextMenu(self.menu)
        self.activated.connect(self._on_activated)
        self.messages: Optional[Messages] = Messages()
        self.messages.clicked.connect(self.details_wanted)
        # Only for desktops where that doesn't work.
        self._about_activity = False
        self.messageClicked.connect(lambda: self.details_wanted.emit(self._about_activity))
        self._shown: tuple = ()
        for folder in folders:
            folder.changed.connect(self.refresh)
        self.show_folders()

    def add(self, folder: Folder) -> None:
        folder.changed.connect(self.refresh)
        self.show_folders()

    def show_folders(self) -> None:
        """After ``self.folders`` has changed."""
        self.open_folder.setVisible(len(self.folders) == 1)
        self.open_menu.menuAction().setVisible(len(self.folders) > 1)
        self.open_menu.clear()
        for folder in self.folders:
            self.open_menu.addAction(folder.name, folder.open)
        self.refresh()

    def _open_folder(self) -> None:
        self.folders[0].open()

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (self.ActivationReason.Trigger, self.ActivationReason.DoubleClick):
            self.open_wanted.emit()

    def notify(self, title: str, text: str, about_activity: bool,
               ) -> Optional[Callable[[], None]]:
        """Returns a function that withdraws it, if that is possible."""
        if self.messages is not None:
            try:
                return self.messages.show(title, text, self.icon(), about_activity)
            except Exception as exc:         # another desktop, or jeepney is not installed
                logger.debug("Showing notifications with Qt: %s", exc)
                self.messages = None
        self._about_activity = about_activity
        self.showMessage(title, text, self.icon())
        return None

    def _stop_now(self) -> None:
        for folder in self.folders:
            if folder.finishing:
                folder.stop_now()

    def refresh(self) -> None:
        worst = max(self.folders, key=lambda f: severity(f.status), default=None)
        status = worst.status if worst else Status(Phase.STOPPED)
        finishing = any(f.finishing for f in self.folders)
        text = texts.title(status, finishing) if worst else tr("No folder to sync")
        paused = bool(self.folders) and all(f.paused for f in self.folders)
        shown = (status.phase, bool(status.errors), text, paused, finishing)
        if shown == self._shown:
            return                           # some desktops make icons blink otherwise
        self._shown = shown
        self.setIcon(status_icon(status))
        self.setToolTip(f"dcache-sync: {text}")
        self.state.setText(text)
        self.pause.setText(tr("Resume") if paused else tr("Pause"))
        self.pause.setEnabled(bool(self.folders))
        self.stop.setVisible(finishing)
