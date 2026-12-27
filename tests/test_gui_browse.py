"""Choosing a folder in dCache."""

from __future__ import annotations

import os
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from dcache_sync import setup  # noqa: E402
from dcache_sync.config import Config  # noqa: E402
from dcache_sync.gui.browse import RemoteChooser  # noqa: E402
from dcache_sync.remote import AdaRemote  # noqa: E402

from fake_remote import FakeRemote  # noqa: E402
from test_gui import wait_for  # noqa: E402
from test_gui_folders import fill, many  # noqa: E402, F401


class Forbidden(Exception):
    status_code = 403


@pytest.fixture
def dcache():
    remote = FakeRemote()
    for name in ("b", "A", "c d", "b/deep"):
        remote.write(f"users/alice/{name}/file", b"x")
    remote.write("users/alice/file.txt", b"x")
    remote.write("users/bob/secret", b"x")
    remote.home = lambda: "/users/alice"
    folders = remote.folders

    def careful(rel):
        if rel == "users/bob":
            raise Forbidden("Permission denied")
        return folders(rel)
    remote.folders = careful
    return remote


@pytest.fixture
def choose(dcache):
    QApplication.instance() or QApplication([])
    made = []

    def make(start=""):
        d = RemoteChooser(None, lambda config: dcache, Config(remote_root="/x"), start)
        made.append(d)
        d.show()
        assert wait_for(lambda: d._job is None)
        return d
    yield make
    for d in made:
        d.reject()


def names(d):
    return [d.list.item(i).text() for i in range(d.list.count())]


def test_look_around(choose):
    d = choose()
    assert d.path == "/users/alice" and names(d) == ["A", "b", "c d"]    # no files
    assert not d.home_button.isEnabled()
    d.list.setCurrentRow(1)
    assert d.target == "/users/alice/b" and d.target in d.message.text()
    QTest.keyClick(d.list, Qt.Key.Key_Return)                # opens it, and that's all
    assert wait_for(lambda: d.path == "/users/alice/b") and d.isVisible()
    assert names(d) == ["deep"] and d.target == "/users/alice/b"
    for path in ("/users/alice", "/users", "/"):
        d.up_button.click()
        assert wait_for(lambda: d._job is None) and d.path == path
    assert not d.up_button.isEnabled() and not d.choose_button.isEnabled()
    d.list.setCurrentRow(0)
    assert d.target == "/users" and d.choose_button.isEnabled()
    d.home_button.click()
    assert wait_for(lambda: d.path == "/users/alice")
    d.choose_button.click()
    assert d.chosen == "/users/alice" and not d.new and not d.isVisible()


@pytest.mark.parametrize("start, path", [
    ("/users/alice/b/", "/users/alice/b"), ("users/alice/not/there", "/users/alice"),
    ("/users/bob", "/users"), ("/", "/")])
def test_start_at_what_was_filled_in(choose, start, path):
    assert choose(start).path == path


def test_no_home_directory(choose, dcache):
    dcache.home = lambda: ""
    d = choose()
    assert d.path == "/" and not d.home_button.isEnabled()


def test_folder_that_you_may_not_open(choose):
    d = choose("/users")
    d.open("/users/bob")
    assert wait_for(lambda: d._job is None)
    assert d.path == "/users" and "denied" in d.message.text() and names(d) == ["alice", "bob"]
    d.open("/gone")
    assert wait_for(lambda: d._job is None) and "no folder '/gone'" in d.message.text()


def test_wrong_login(choose, dcache):
    def home():
        raise RuntimeError("the token has expired")
    dcache.home = home
    d = choose()
    assert "expired" in d.message.text()
    assert not (d.choose_button.isEnabled() or d.new_button.isEnabled())


def test_new_folder(choose, dcache):
    d = choose()
    for wrong in ("", " ", "a/b", ".."):
        d.make(wrong)
        assert d.isVisible() and "can't be the name" in d.message.text()
    d.make(" mine ")
    assert (d.chosen, d.new) == ("/users/alice/mine", True)
    assert "users/alice/mine" not in dcache.dirs             # not yet
    d = choose()
    d.make("b")
    assert (d.chosen, d.new) == ("/users/alice/b", False)


def test_close_while_loading(choose, dcache):
    d = choose()
    gate, folders = threading.Event(), dcache.folders
    dcache.folders = lambda rel: (gate.wait(5), folders(rel))[1]
    d.open("/users")
    job = d._job
    d.reject()
    gate.set()
    assert job.forgotten and d.path == "/users/alice"


def test_in_the_dialog_for_adding(many, tmp_path):           # noqa: F811
    a = many("one")
    whole = a.connect(Config(remote_root="/"))
    whole.write("users/alice/x/file", b"x")
    whole.home = lambda: "/users/alice"
    d = fill(a, tmp_path / "mine", "")
    d.login.api.setText("http://x")
    d.browse_remote.click()
    assert "https://" in d.hint.text()
    d.login.api.setText("https://x/api/v1")
    d.browse_remote.click()
    assert wait_for(lambda: d.chooser.path == "/users/alice")
    d.chooser.make("new")
    assert d.remote.text() == "/users/alice/new" and d.create.isChecked()
    d.remote.setText("/users/alice/x")
    d.browse_remote.click()
    assert wait_for(lambda: d.chooser.path == "/users/alice/x")
    d.chooser.choose_button.click()
    assert d.remote.text() == "/users/alice/x" and not d.create.isChecked()
    d.local.setText(str(tmp_path / "one"))                   # set up before
    d.reject()


def test_ada():
    calls = []

    def get(endpoint, params=None):
        calls.append((endpoint, params))
        return {"fileType": "DIR", "children": [{"fileName": "d", "fileType": "DIR"},
                                                {"fileName": "f", "fileType": "REGULAR"}]}
    client = SimpleNamespace(_api=SimpleNamespace(get=get), auth=None,
                             whoami=lambda: SimpleNamespace(home="/users/alice"))
    remote = AdaRemote(client, "/")
    assert remote.folders("") == ["d"] and remote.folders("a/b") == ["d"]
    assert calls == [("namespace/%2F", {"children": "true"}),
                     ("namespace/%2Fa%2Fb", {"children": "true"})]
    assert remote.home() == "/users/alice"
    assert setup.parent("/a/b") == "/a" and setup.parent("/a") == "/" == setup.parent("/")
