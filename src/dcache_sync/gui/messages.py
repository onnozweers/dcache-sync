"""Notifications that can be withdrawn when they are no longer true.

Qt can only show one. Then it stays in the list of the desktop, and Ubuntu's dock
goes on counting it. So on Linux we talk to the desktop directly. This doesn't use
QtDBus, because Python can't send an unsigned number with it.
"""

from __future__ import annotations

import logging
import os
import tempfile
from collections import deque
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, QSocketNotifier, Signal
from PySide6.QtGui import QIcon

from dcache_sync.gui.desktop import NAME, menu_file
from dcache_sync.gui.texts import tr

logger = logging.getLogger(__name__)

SERVICE = "org.freedesktop.Notifications"
#: Wait at most this many seconds for the desktop.
TIMEOUT = 2


class Messages(QObject):
    """``show`` raises an exception if it doesn't work on this desktop."""

    #: A notification was clicked; whether it's about the Activity tab.
    clicked = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self._connection = None
        self._notifier: Optional[QSocketNotifier] = None
        self._received: deque = deque()
        self._shown: dict[int, bool] = {}
        self._icons: Optional[tempfile.TemporaryDirectory] = None

    def show(self, title: str, text: str, icon: QIcon, about_activity: bool,
             ) -> Callable[[], None]:
        """Returns a function that withdraws it."""
        hints = {}
        if menu_file().exists():
            hints["desktop-entry"] = ("s", NAME)
        try:
            self._connect()
            number, = self._call("Notify", "susssasa{sv}i", (
                NAME, 0, self._icon_file(icon), title, text, ["default", tr("Open")], hints, -1))
        except Exception:
            self.close()
            raise
        self._shown[number] = about_activity
        self._handle()                       # what came in before the answer
        connection = self._connection
        return lambda: self._withdraw(number, connection)

    def close(self) -> None:
        """Notifications that are shown now stay there."""
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier.deleteLater()
            self._notifier = None
        if self._connection is not None:
            self._connection.close()
            self._connection = None
        self._shown.clear()
        self._received.clear()
        if self._icons is not None:
            self._icons.cleanup()
            self._icons = None

    def _connect(self) -> None:
        if self._connection is not None:
            return
        from jeepney import MatchRule, message_bus
        from jeepney.io.blocking import open_dbus_connection
        from jeepney.wrappers import unwrap_msg

        self._connection = open_dbus_connection()
        rule = MatchRule(type="signal", interface=SERVICE, path="/" + SERVICE.replace(".", "/"))
        self._connection.filter(rule, queue=self._received)
        unwrap_msg(self._connection.send_and_get_reply(message_bus.AddMatch(rule),
                                                       timeout=TIMEOUT))
        self._notifier = QSocketNotifier(self._connection.sock.fileno(),
                                         QSocketNotifier.Type.Read, self)
        self._notifier.activated.connect(self._read)

    def _message(self, method: str, signature: str, values: tuple):
        from jeepney import DBusAddress, new_method_call

        address = DBusAddress("/" + SERVICE.replace(".", "/"), SERVICE, SERVICE)
        return new_method_call(address, method, signature, values)

    def _call(self, method: str, signature: str, values: tuple) -> tuple:
        from jeepney.wrappers import unwrap_msg

        return unwrap_msg(self._connection.send_and_get_reply(
            self._message(method, signature, values), timeout=TIMEOUT))

    def _icon_file(self, icon: QIcon) -> str:
        if self._icons is None:
            self._icons = tempfile.TemporaryDirectory(prefix="dcache-sync-")
        path = Path(self._icons.name, f"{icon.cacheKey()}.png")
        if not path.exists():
            icon.pixmap(64, 64).save(str(path))
        return str(path)

    def _withdraw(self, number: int, connection) -> None:
        # Not if the user has closed it, or if it's from before a new connection.
        if connection is not self._connection or self._shown.pop(number, None) is None:
            return
        try:
            connection.send(self._message("CloseNotification", "u", (number,)))
        except OSError as exc:
            logger.debug("Can't withdraw a notification: %s", exc)
            self.close()

    def _read(self) -> None:
        try:
            while True:
                self._connection.recv_messages(timeout=0)
        except TimeoutError:
            pass                             # that was all
        except Exception as exc:
            logger.debug("Lost the connection to the desktop: %s", exc)
            self.close()
            return
        self._handle()

    def _handle(self) -> None:
        from jeepney import HeaderFields

        while self._received:
            message = self._received.popleft()
            kind = message.header.fields.get(HeaderFields.member)
            number = message.body[0] if message.body else None
            if number not in self._shown:    # another program's
                continue
            if kind == "ActivationToken":    # Qt needs it to bring up the window (Wayland)
                os.environ["XDG_ACTIVATION_TOKEN"] = message.body[1]
            elif kind == "ActionInvoked":
                self.clicked.emit(self._shown[number])
            elif kind == "NotificationClosed":
                del self._shown[number]
