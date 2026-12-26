"""The ``dcache-sync-gui`` command."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Optional

from dcache_sync import __version__

logger = logging.getLogger("dcache_sync.gui")

#: When stopping at once, wait at most this many seconds for clean-up. What
#: is left behind is cleaned up next time.
GRACE = 5


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dcache-sync-gui",
        description="Keep a folder in sync with dCache, with a tray icon.")
    parser.add_argument("folder", nargs="?",
                        help="a folder that was set up with 'dcache-sync init' "
                             "(default: the one of last time)")
    parser.add_argument("--debug", action="store_true", help="log more")
    parser.add_argument("--version", action="version", version=f"dcache-sync {__version__}")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        import PySide6.QtWidgets  # noqa: F401
    except ImportError as exc:
        print(f"The window needs PySide6 ({exc}). Install it with: "
              "pip install 'dcache-sync[gui]'", file=sys.stderr)
        return 2
    from dcache_sync.cli import find_root, make_syncer

    root = find_root(args.folder) if args.folder else None
    code = App(root, make_syncer).run()
    # A thread may still be waiting for an answer from dCache, for minutes.
    logging.shutdown()
    sys.stdout.flush()
    os._exit(code)


class App:
    """Puts the parts together."""

    def __init__(self, root: Optional[Path], make_syncer, settings=None) -> None:
        from PySide6.QtCore import QSettings, QTimer
        from PySide6.QtWidgets import QApplication, QSystemTrayIcon

        from dcache_sync.gui.icons import BLUE, icon

        QApplication.setApplicationName("dcache-sync")
        QApplication.setDesktopFileName("dcache-sync")
        self.qt = QApplication.instance() or QApplication(["dcache-sync"])
        self.qt.setQuitOnLastWindowClosed(False)
        self.qt.setWindowIcon(icon("sync", BLUE))
        self.settings = settings or QSettings("dcache-sync", "gui")
        self.make_syncer = make_syncer
        self.root = root
        self.has_tray = QSystemTrayIcon.isSystemTrayAvailable()
        self.folders: list = []
        self.window = self.tray = self.question = self.server = None
        self._quitting = False
        self._force = QTimer(interval=GRACE * 1000, singleShot=True)
        self._force.timeout.connect(self.qt.quit)

    def run(self) -> int:
        if self._other_instance():
            print("dcache-sync-gui is already running; showing its window.")
            return 0
        self.build()
        for number in (signal.SIGINT, signal.SIGTERM):
            signal.signal(number, lambda *_: self.stop_now())
        # Python only handles signals when it's running.
        from PySide6.QtCore import QTimer
        beat = QTimer(interval=500)
        beat.timeout.connect(lambda: None)
        beat.start()
        # Logging out: there is no time to finish anything.
        self.qt.commitDataRequest.connect(lambda _: self.stop_now())
        for folder in self.folders:
            folder.start()
        self.window.bring_up()
        return self.qt.exec()

    def build(self) -> None:
        from dcache_sync.config import Config
        from dcache_sync.gui.folder import Folder
        from dcache_sync.gui.notify import Notifier
        from dcache_sync.gui.tray import Tray
        from dcache_sync.gui.window import Window

        if self.root is not None:
            self.settings.setValue("folders", [str(self.root)])
        # For now, one folder; the rest is ready for more.
        saved = self.settings.value("folders") or []
        roots = [Path(p) for p in ([saved] if isinstance(saved, str) else saved)][:1]
        self.folders = [Folder(r, self.make_syncer) for r in roots
                        if r == self.root or Config.path_for(r).is_file()]
        self.window = Window(self.folders, self.has_tray)
        self.window.quit_wanted.connect(self.quit)
        for card in self.window.cards:
            card.pause_clicked.connect(lambda c=card: self.toggle_pause([c.folder]))
        for folder in self.folders:
            folder.ended.connect(self._on_ended)
        if self.has_tray:
            self.tray = Tray(self.folders)
            self.tray.open_wanted.connect(self.window.bring_up)
            self.tray.pause_wanted.connect(lambda: self.toggle_pause(self.folders))
            self.tray.quit_wanted.connect(self.quit)
            self.tray.details_wanted.connect(self._show_details)
            self.tray.show()
        self.notifier = Notifier(self.folders, self._notify)

    # ---- notifications ----

    def _notify(self, title: str, text: str, about_activity: bool) -> None:
        if self.window.isActiveWindow() and not about_activity:
            return                           # you're looking at it
        if self.tray is not None:
            self.tray.notify(title, text, about_activity)
        else:
            self.qt.alert(self.window)       # makes the task bar blink

    def _show_details(self, about_activity: bool) -> None:
        if about_activity:
            self.window.show_activity()
        else:
            self.window.setCurrentIndex(0)
        self.window.bring_up()

    # ---- one instance ----

    def _other_instance(self) -> bool:
        """Is this program already running for this user? Then show its window."""
        from PySide6.QtNetwork import QLocalServer, QLocalSocket

        name = f"dcache-sync-gui-{getpass.getuser()}"
        socket = QLocalSocket()
        socket.connectToServer(name)
        if socket.waitForConnected(500):
            return True
        QLocalServer.removeServer(name)      # left behind after a crash
        self.server = QLocalServer()
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._on_connection)
        if not self.server.listen(name):
            logger.debug("Can't listen on '%s': %s", name, self.server.errorString())
        return False

    def _on_connection(self) -> None:
        connection = self.server.nextPendingConnection()
        if connection is not None:
            connection.disconnected.connect(connection.deleteLater)
            connection.disconnectFromServer()
        self.window.bring_up()

    # ---- pausing and quitting ----

    def _ask(self, folders: list, proceed) -> None:
        from dcache_sync.gui.window import ask_finish

        if self.question is not None:
            self.question.reject()
        # Without a visible window, the question gets its own.
        parent = self.window if self.window.isVisible() else None
        box = ask_finish(parent, folders, proceed)
        self.question = box
        if box is not None:
            box.finished.connect(lambda _: self._forget_question(box))
            box.raise_()
            box.activateWindow()

    def _forget_question(self, box) -> None:
        if self.question is box:
            self.question = None

    def toggle_pause(self, folders: list) -> None:
        if folders and all(f.paused for f in folders):
            for f in folders:
                f.resume()
            return
        todo = [f for f in folders if not f.paused]
        self._ask(todo, lambda finish: [f.pause(finish) for f in todo])

    def quit(self) -> None:
        if self._quitting:
            if any(f.finishing for f in self.folders):
                self.window.bring_up()       # shows "Stop now"
            else:
                self.stop_now()              # don't wait for dCache any longer
            return
        self._ask(self.folders, self._stop)

    def stop_now(self) -> None:
        self._stop(False)

    def _stop(self, finish: bool) -> None:
        self._quitting = True
        if not finish:
            self._force.start()
        for folder in self.folders:
            folder.stop(finish)
        self._on_ended()

    def _on_ended(self) -> None:
        if self._quitting and not any(f.running for f in self.folders):
            self.qt.quit()


if __name__ == "__main__":
    sys.exit(main())
