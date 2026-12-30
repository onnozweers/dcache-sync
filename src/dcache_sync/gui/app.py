"""The ``dcache-sync-gui`` command."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Callable, Optional

from dcache_sync.context import current_folder
from dcache_sync.limiter import Limits
from dcache_sync.movers import Movers
from dcache_sync.version import ShowVersion, details

logger = logging.getLogger("dcache_sync.gui")

#: When stopping at once, wait at most this many seconds for clean-up. What
#: is left behind is cleaned up next time.
GRACE = 5
#: Wait at most this many seconds for the desktop to show tray icons.
TRAY_TRIES = 60


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dcache-sync-gui",
        description="Keep folders in sync with dCache, with a tray icon.")
    parser.add_argument("folder", nargs="?",
                        help="also sync this folder, that was set up with 'dcache-sync init' "
                             "(you can also add folders in the window)")
    parser.add_argument("--background", action="store_true",
                        help="start with only the tray icon, without the window")
    parser.add_argument("--add-to-menu", action="store_true",
                        help="add dcache-sync to the menu with applications, and stop")
    parser.add_argument("--remove-from-menu", action="store_true",
                        help="undo that, also don't start at login any more, and stop")
    parser.add_argument("--debug", action="store_true", help="log more")
    parser.add_argument("--version", action=ShowVersion)
    return parser


def _name_folder(record: logging.LogRecord) -> bool:
    """For the messages in the terminal: tell which folder it is about."""
    folder = current_folder()                # this runs in the thread that logs
    record.about = f"[{Path(folder).name}] " if folder else ""
    return True


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(about)s%(message)s",
                        datefmt="%H:%M:%S")
    for handler in logging.getLogger().handlers:
        handler.addFilter(_name_folder)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if args.add_to_menu or args.remove_from_menu:
        return change_menu(args.add_to_menu)
    try:
        import PySide6.QtWidgets  # noqa: F401
    except ImportError as exc:
        print(f"The window needs PySide6 ({exc}). Install it with: "
              "pip install 'dcache-sync[gui]'", file=sys.stderr)
        return 2
    from dcache_sync.cli import connect, find_root, make_syncer
    from dcache_sync.gui.log import default_file

    root = find_root(args.folder) if args.folder else None
    code = App(root, make_syncer, connect=connect, log_file=default_file(),
               background=args.background).run()
    # A thread may still be waiting for an answer from dCache, for minutes.
    logging.shutdown()
    sys.stdout.flush()
    os._exit(code)


def change_menu(add: bool) -> int:
    from dcache_sync.gui import desktop

    if not desktop.supported():
        print("This is only possible on Linux.", file=sys.stderr)
        return 2
    try:
        if not add:
            desktop.set_starts_at_login(False)
        desktop.set_in_menu(add)
    except OSError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(f"{'Made' if add else 'Removed'} {desktop.menu_file()}")
    return 0


class App:
    """Puts the parts together."""

    def __init__(self, root: Optional[Path], make_syncer, settings=None, connect=None,
                 log_file: Optional[Path] = None, background: bool = False) -> None:
        from PySide6.QtCore import QSettings, QTimer
        from PySide6.QtWidgets import QApplication, QSystemTrayIcon

        from dcache_sync.gui.icons import BLUE, icon

        QApplication.setApplicationName("dcache-sync")
        QApplication.setDesktopFileName("dcache-sync")
        self.qt = QApplication.instance() or QApplication(["dcache-sync"])
        self.qt.setQuitOnLastWindowClosed(False)
        self.qt.setWindowIcon(icon("sync", BLUE))
        self.settings = settings or QSettings("dcache-sync", "gui")
        self.limits = Limits(*self._saved_limits())      # shared by all folders
        self.movers: dict[str, Movers] = {}              # shared per dCache

        def limited(root: Path):
            syncer = make_syncer(root)
            remote = syncer.remote
            remote.limits = self.limits
            if remote.slots is not None:
                remote.slots.movers = self.movers.setdefault(remote.server,
                                                             remote.slots.movers)
            return syncer
        self.make_syncer, self.connect = limited, connect
        self.log_file = log_file
        self.background = background         # don't show the window
        self.root = root                     # a folder to add
        self.has_tray = QSystemTrayIcon.isSystemTrayAvailable()
        self.folders: list = []
        self.window = self.tray = self.question = self.server = None
        self.add_dialog = self.box = None
        self._removing: list = []
        self._quitting = False
        self._force = QTimer(interval=GRACE * 1000, singleShot=True)
        self._force.timeout.connect(self.qt.quit)

    def run(self) -> int:
        from PySide6.QtCore import qVersion

        if self._other_instance():
            print("dcache-sync-gui is already running; showing its window"
                  + (f" and adding '{self.root}'." if self.root else "."))
            return 0
        self.build()
        self._log_to_file()
        logging.getLogger().addHandler(self.store)
        logger.info("Started the window with %s, Qt %s.", details(), qVersion())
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
        self._repair_menu()
        if not self.background:
            self.window.bring_up()
        self._wait_for_tray()
        code = self.qt.exec()
        logger.info("Stopped.")
        return code

    def _repair_menu(self) -> None:
        from dcache_sync.gui import desktop

        if desktop.supported():
            try:
                desktop.repair()
            except OSError as exc:
                logger.debug("Can't change the menu item: %s", exc)

    def _wait_for_tray(self) -> None:
        """Just after logging in, the desktop may not be ready to show icons."""
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QSystemTrayIcon

        if self.tray is not None:
            return
        self._tries = 0

        def look() -> None:
            self._tries += 1
            if QSystemTrayIcon.isSystemTrayAvailable():
                timer.stop()
                self.add_tray()
            elif self._tries == TRAY_TRIES:
                timer.stop()
                if self.background and not self.window.isVisible():
                    self.window.showMinimized()        # or you can't reach it
        timer = self._tray_timer = QTimer(interval=1000)
        timer.timeout.connect(look)
        timer.start()

    def _log_to_file(self) -> None:
        from dcache_sync.gui.log import file_handler

        if self.log_file is not None:
            try:
                logging.getLogger().addHandler(file_handler(self.log_file))
            except OSError as exc:
                logger.warning("There is no log file: %s", exc)

    def build(self) -> None:
        from dcache_sync.gui.log import LogTab, Store, read_back
        from dcache_sync.gui.notify import Notifier
        from dcache_sync.gui.window import Window

        self.store = Store()
        earlier = read_back(self.log_file) if self.log_file is not None else []
        self.window = Window(self.has_tray, self.connect, LogTab(self.store, earlier))
        self.window.quit_wanted.connect(self.quit)
        self.window.pause_wanted.connect(lambda folder: self.toggle_pause([folder]))
        self.window.add_wanted.connect(self.ask_new_folder)
        self.window.remove_wanted.connect(self.ask_remove)
        self.window.settings.folders.save_wanted.connect(self.save_settings)
        self.window.settings.program.show_limits(*self._saved_limits())
        self.window.settings.program.limits_changed.connect(self.set_limits)
        if self.has_tray:
            self.add_tray()
        self.notifier = Notifier(self._notify, self.settings)
        saved = self.settings.value("folders") or []
        for path in [saved] if isinstance(saved, str) else saved:
            self.add_folder(Path(path))
        if self.root is not None:
            self.add_folder(self.root)

    def add_tray(self) -> None:
        from dcache_sync.gui.tray import Tray

        self.tray = Tray(self.folders)
        self.tray.open_wanted.connect(self.window.bring_up)
        self.tray.pause_wanted.connect(lambda: self.toggle_pause(self.folders))
        self.tray.quit_wanted.connect(self.quit)
        self.tray.details_wanted.connect(self._show_details)
        self.tray.show()
        self.has_tray = self.window.has_tray = True

    # ---- folders ----

    def add_folder(self, root: Path):
        """Show a folder that was set up. It still has to be started."""
        from dcache_sync.gui.folder import Folder

        folder = next((f for f in self.folders if f.root == root), None)
        if folder is not None:
            return folder
        folder = Folder(root, self.make_syncer)
        self.folders.append(folder)
        folder.ended.connect(lambda: self._on_ended(folder))
        self.window.add_folder(folder)
        self.notifier.add(folder)
        if self.tray is not None:
            self.tray.add(folder)
        self._save_folders()
        return folder

    def _save_folders(self) -> None:
        # Also a folder that isn't there now, for example on a USB disk.
        self.settings.setValue("folders", [str(f.root) for f in self.folders])

    def ask_new_folder(self) -> None:
        from dcache_sync.gui.add import AddDialog

        if self.add_dialog is not None:
            return
        dialog = self.add_dialog = AddDialog(self.window, self.connect, self.make_syncer,
                                             [f.root for f in self.folders])
        dialog.added.connect(lambda root: self.add_folder(root).start())
        dialog.finished.connect(self._forget_add_dialog)
        dialog.open()

    def _forget_add_dialog(self) -> None:
        self.add_dialog.deleteLater()
        self.add_dialog = None

    def ask_remove(self, folder) -> None:
        from PySide6.QtWidgets import QMessageBox

        from dcache_sync.gui.texts import tr

        box = self.box = QMessageBox(self.window)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("dcache-sync")
        box.setText(tr("Stop syncing {folder}?", folder=folder.name))
        box.setInformativeText(tr("No files are deleted, here or in dCache. "
                                  "You can add the folder again later."))
        yes = box.addButton(tr("Stop syncing"), QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)

        def done() -> None:
            clicked = box.clickedButton()
            box.deleteLater()
            if clicked is yes:
                self._ask([folder], lambda finish: self._remove(folder, finish))
        box.finished.connect(done)
        box.open()

    def _remove(self, folder, finish: bool) -> None:
        self._removing.append(folder)
        folder.stop(finish)

    def _saved_limits(self) -> tuple[int, int]:
        def read(name: str) -> int:
            try:
                return max(0, int(self.settings.value(name) or 0))
            except ValueError:
                return 0
        return read("upload_limit"), read("download_limit")

    def set_limits(self, upload: int, download: int) -> None:
        self.settings.setValue("upload_limit", upload)
        self.settings.setValue("download_limit", download)
        self.limits.set(upload, download)

    def save_settings(self, folder, config) -> None:
        from dcache_sync import setup

        page = self.window.settings.folders.pages[folder]

        def change() -> None:
            try:
                setup.save(folder.root, config)
            except OSError as exc:
                page.message.setText(str(exc))
            else:
                page.saved()
        # While nothing is running, because what was synced may be forgotten.
        self._ask([folder], lambda finish: folder.restart(finish, change))

    # ---- notifications ----

    def _notify(self, title: str, text: str, about_activity: bool,
                ) -> Optional[Callable[[], None]]:
        if self.window.isActiveWindow() and not about_activity:
            return None                      # you're looking at it
        if self.tray is not None:
            return self.tray.notify(title, text, about_activity)
        self.qt.alert(self.window)           # makes the task bar blink
        return None

    def _show_details(self, about_activity: bool) -> None:
        self.window.show_tab(self.window.activity if about_activity else self.window.status)
        self.window.bring_up()

    # ---- one instance ----

    def _other_instance(self) -> bool:
        """Is this program already running for this user? Then show its window."""
        from PySide6.QtNetwork import QLocalServer, QLocalSocket

        name = f"dcache-sync-gui-{getpass.getuser()}"
        socket = QLocalSocket()
        socket.connectToServer(name)
        if socket.waitForConnected(500):
            if self.root is not None:
                socket.write(str(self.root).encode())
                socket.waitForBytesWritten(500)
            socket.disconnectFromServer()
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
            connection.disconnected.connect(lambda: self._on_message(connection))
            if connection.state() is connection.LocalSocketState.UnconnectedState:
                self._on_message(connection)
        self.window.bring_up()

    def _on_message(self, connection) -> None:
        """The other instance may have been started with a folder."""
        from dcache_sync.config import Config

        text = bytes(connection.readAll()).decode(errors="replace")
        connection.deleteLater()
        if text and Config.path_for(Path(text)).is_file():
            self.add_folder(Path(text)).start()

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
        if self.add_dialog is not None:
            self.add_dialog.reject()
        if not finish:
            self._force.start()
        for folder in list(self.folders):
            folder.stop(finish)
        self._on_ended()

    def _on_ended(self, folder=None) -> None:
        if folder in self._removing:
            self._removing.remove(folder)
            self.folders.remove(folder)
            self._save_folders()
            self.window.remove_folder(folder)
            self.notifier.remove(folder)
            if self.tray is not None:
                self.tray.show_folders()
            folder.deleteLater()
        if self._quitting and not any(f.running for f in self.folders):
            self.qt.quit()


if __name__ == "__main__":
    sys.exit(main())
