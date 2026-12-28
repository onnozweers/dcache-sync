"""Notifications that are withdrawn, with a stand-in for the desktop."""

from __future__ import annotations

import os
import socket
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
jeepney = pytest.importorskip("jeepney")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from jeepney.io import blocking  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from dcache_sync.gui.icons import status_icon  # noqa: E402
from dcache_sync.gui.tray import Tray  # noqa: E402
from dcache_sync.status import Phase, Status  # noqa: E402

from test_gui import app, wait_for  # noqa: E402, F401
from test_gui_activity import idle  # noqa: E402


class Desktop:
    """The connection, and the desktop on the other side."""

    def __init__(self):
        self.sock, self.other = socket.socketpair()
        self.shown, self.last, self.waiting, self.icon = {}, 0, [], None

    def filter(self, rule, queue):
        self.queue = queue

    def send_and_get_reply(self, message, timeout):
        message.serialise(serial=1)                      # are the types right?
        body = ()
        if message.header.fields[jeepney.HeaderFields.member] == "Notify":
            self.last += 1
            self.shown[self.last] = message.body[3:5]
            self.icon, body = message.body[2], (self.last,)
        return SimpleNamespace(body=body, header=SimpleNamespace(
            message_type=jeepney.MessageType.method_return))

    def send(self, message):
        message.serialise(serial=1)
        del self.shown[message.body[0]]

    def signal(self, name, *values):
        self.waiting.append(SimpleNamespace(body=values, header=SimpleNamespace(
            fields={jeepney.HeaderFields.member: name})))
        self.other.send(b"x")

    def recv_messages(self, timeout):
        if not self.waiting:
            raise TimeoutError
        self.sock.recv(1)
        self.queue.append(self.waiting.pop(0))

    def close(self):
        self.sock.close()


@pytest.fixture
def desktop(monkeypatch):
    QApplication.instance() or QApplication([])
    made = Desktop()
    monkeypatch.setattr(blocking, "open_dbus_connection", lambda: made)
    yield made
    made.close()
    made.other.close()


@pytest.fixture
def tray(desktop):
    tray = Tray([])
    yield tray
    if tray.messages is not None:
        tray.messages.close()


def test_a_problem_is_withdrawn_when_it_is_over(app, desktop):  # noqa: F811
    a = app(files=1)
    folder = a.folders[0]
    assert idle(a) and not desktop.shown
    folder._set_status(Status(Phase.AUTH, "expired"))
    assert list(desktop.shown.values()) == [("Can't log in to dCache", "expired")]
    folder._set_status(Status(Phase.OFFLINE))
    assert desktop.shown                                 # we don't know yet
    folder._set_status(Status(Phase.FULL, "quota"))
    assert list(desktop.shown.values()) == [("No space left", "quota")]
    folder._set_status(Status(Phase.IDLE))
    assert not desktop.shown
    folder._set_status(Status(Phase.AUTH, "again"))
    a.notifier.remove(folder)
    assert not desktop.shown
    a.tray.messages.close()


def test_clicking_a_notification(tray, desktop, monkeypatch):
    monkeypatch.delenv("XDG_ACTIVATION_TOKEN", raising=False)
    wanted = []
    tray.details_wanted.connect(wanted.append)
    tray.notify("Conflict", "", True)
    tray.notify("Problem", "", False)
    assert os.path.getsize(desktop.icon) > 0
    desktop.signal("ActionInvoked", 99, "default")       # of another program
    desktop.signal("ActivationToken", 1, "token")
    desktop.signal("ActionInvoked", 1, "default")
    desktop.signal("ActionInvoked", 2, "default")
    assert wait_for(lambda: wanted == [True, False])
    assert os.environ.pop("XDG_ACTIVATION_TOKEN") == "token"


def test_the_user_closed_it_already(tray, desktop):
    withdraw = tray.notify("Problem", "", False)
    desktop.signal("NotificationClosed", 1, 2)
    assert wait_for(lambda: not tray.messages._shown)
    withdraw()
    assert 1 in desktop.shown                            # nothing was sent


def test_a_new_connection_after_an_error(tray, desktop, monkeypatch):
    old = tray.notify("Problem", "", False)
    monkeypatch.setattr(desktop, "recv_messages", lambda timeout: 1 / 0)
    desktop.other.send(b"x")
    assert wait_for(lambda: tray.messages._connection is None)
    new = Desktop()
    monkeypatch.setattr(blocking, "open_dbus_connection", lambda: new)
    tray.notify("Problem", "", False)
    old()                                                # had the same number
    assert new.shown
    tray.messages.close()
    new.other.close()


def test_a_desktop_that_cannot_do_it(tray, monkeypatch):
    def fail():
        raise OSError("no bus")
    monkeypatch.setattr(blocking, "open_dbus_connection", fail)
    shown = []
    monkeypatch.setattr(tray, "showMessage", lambda *args: shown.append(args[0]))
    tray.setIcon(status_icon(Status(Phase.IDLE)))
    assert tray.notify("Conflict", "", True) is None
    assert tray.notify("Problem", "", False) is None
    assert shown == ["Conflict", "Problem"]
