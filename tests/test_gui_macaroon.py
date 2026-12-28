"""Macaroons in the window."""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QPoint, QPointF, QSettings, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from dcache_sync import macaroon  # noqa: E402
from dcache_sync.config import Config  # noqa: E402
from dcache_sync.gui.browse import RemoteChooser  # noqa: E402
from dcache_sync.gui.notify import Notifier  # noqa: E402
from dcache_sync.gui.paste import PasteDialog  # noqa: E402
from dcache_sync.macaroon import DAY, LoginProblem  # noqa: E402
from dcache_sync.remote import AdaRemote  # noqa: E402
from dcache_sync.status import Phase, Status  # noqa: E402

from test_gui import wait_for  # noqa: E402
from test_gui_folders import FAST, fill, idle, many  # noqa: E402, F401
from test_macaroon import ALL, before, make, write  # noqa: E402


@pytest.fixture(autouse=True)
def config_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return tmp_path / "config/dcache-sync/macaroons"


def files(folder: Path) -> list[Path]:
    return sorted(folder.iterdir()) if folder.is_dir() else []


# ---- files and pasted text ----

def test_find_a_macaroon_in_what_was_pasted():
    token = make(before(3600), "path:/data", ALL)
    for text in (token, f"\n  {token}\n", token[:70] + "\n" + token[70:],
                 f"[alice]\ntype = webdav\nurl = https://x\nbearer_token = {token}\n",
                 f"https://dcache.example.org/data?authz={token}"):
        assert macaroon.find(text) == token
    for text in ("", "hello", token[:-20], "https://dcache.example.org/data", "bearer_token = "):
        with pytest.raises(LoginProblem, match="not a macaroon"):
            macaroon.find(text)


def test_saving_keeps_the_rest_of_the_file(tmp_path):
    path = tmp_path / "new folder/m.conf"
    one, two = make(ALL), make("path:/x", ALL)
    macaroon.save(str(path), one)
    assert path.read_text() == one + "\n" and stat.S_IMODE(path.stat().st_mode) == 0o600
    path.write_text(f"[alice]\nurl = https://x\nbearer_token = {one}\nvendor = other\n")
    macaroon.save(str(path), two)
    assert path.read_text() == f"[alice]\nurl = https://x\nbearer_token = {two}\nvendor = other\n"
    assert macaroon.load(str(path)).path == "/x" and files(path.parent) == [path]
    assert macaroon.load(str(tmp_path)) is None and macaroon.load("/none") is None


@pytest.mark.parametrize("days, left, level", [
    (30, 8, 0), (30, 6.9, 1), (30, 0.9, 2),       # a week and a day before
    (7, 4, 0), (7, 3.4, 1), (7, 0.9, 2),          # halfway, and a day before
    (1, 0.6, 0), (1, 0.4, 1), (1, 0.01, 1)])      # halfway
def test_when_to_warn(days, left, level):
    now = 1e9
    assert macaroon.warning(now + left * DAY, now + (left - days) * DAY, now) == level


# ---- dialogs ----

def test_paste_dialog():
    QApplication.instance() or QApplication([])
    used = []
    d = PasteDialog(None, used.append, ("/data",))
    d.open()
    assert not d.ok_button.isEnabled()
    for text, message in (("x", "not a macaroon"), (make("path:/other", ALL), "'/other'"),
                          (make("activity:LIST"), "doesn't allow"),
                          (make(before(-5), ALL), "This macaroon expired")):
        d.text.setPlainText(text)
        d.ok_button.click()
        assert message in d.message.text() and d.isVisible() and not used
    good = make(before(3600), "path:/data", ALL)
    d.text.setPlainText(good)
    assert d.message.text() == ""
    d.ok_button.click()
    assert used == [good] and not d.isVisible()


def paste(owner, token: str) -> None:
    owner.login.method.setCurrentIndex(owner.login.method.findData("tokenfile"))
    owner.login.paste_button.click()
    owner.login.dialog.text.setPlainText(token)
    owner.login.dialog.ok_button.click()


def test_add_a_folder_with_a_pasted_macaroon(many, tmp_path, config_home):  # noqa: F811
    a = many(start=False)
    d = fill(a, tmp_path / "mine", "")
    assert d.login.paste_button.isHidden()                    # netrc
    paste(d, make(before(3600), "path:/data", ALL))
    paste(d, make(before(7200), "path:/data", ALL))           # changed their mind
    assert d.remote.text() == "/data" and len(files(config_home)) == 2
    d.login.test_button.click()
    assert wait_for(lambda: "macaroon from alice. It is valid until" in d.login.result.text())
    d.next_button.click()
    assert wait_for(lambda: d.pages.currentIndex() == 1)
    d.start_button.click()
    [file] = files(config_home)
    assert Config.load(tmp_path / "mine").tokenfile == str(file)
    [folder] = a.folders
    assert idle(folder)
    card = a.window.cards[0]
    assert "valid until" in card.macaroon.text() and card.macaroon_button.isHidden()


@pytest.mark.parametrize("after_next", [False, True])
def test_cancel_removes_the_pasted_macaroon(many, tmp_path, config_home, after_next):  # noqa: F811
    d = fill(many(start=False), tmp_path / "mine", "")
    paste(d, make(before(3600), "path:/data", ALL))
    if after_next:
        d.next_button.click()
        assert wait_for(lambda: d.pages.currentIndex() == 1)
    d.reject()
    assert files(config_home) == [] and not (tmp_path / "mine").exists()


def test_the_root_of_a_chroot_macaroon_can_be_synced(many, tmp_path):  # noqa: F811
    d = fill(many(start=False), tmp_path / "mine", "/")
    paste(d, make(before(3600), "path:/data", ALL))
    d.next_button.click()
    assert "Fill in the folder in dCache" in d.hint.text()
    d.remote.clear()
    paste(d, make(before(3600), "root:/data", ALL))
    assert d.remote.text() == "/"
    d.next_button.click()
    assert wait_for(lambda: d.pages.currentIndex() == 1)
    assert Config.load(tmp_path / "mine").remote_root == "/"


def test_choose_the_root_of_a_chroot_macaroon(tmp_path):
    QApplication.instance() or QApplication([])
    from fake_remote import FakeRemote
    for caveat, allowed in (("root:/data", True), ("path:/data", False)):
        name = write(tmp_path / "m", make(before(3600), caveat, ALL))
        d = RemoteChooser(None, lambda c: FakeRemote(), Config(remote_root="/x", tokenfile=name),
                          "/")
        assert wait_for(lambda: d._job is None)
        assert d.path == "/" and d.choose_button.isEnabled() is allowed
        d.reject()


def test_browsing_starts_in_the_folder_of_the_macaroon():
    client = SimpleNamespace(_api=None, auth=SimpleNamespace(token=make("path:/data/x", ALL)))
    assert AdaRemote(client, "/").home() == "/data/x"


def test_undo_in_the_settings_removes_the_pasted_macaroon(many, config_home):  # noqa: F811
    a = many("one", start=False)
    page = a.window.settings.folders.pages[a.folders[0]]
    paste(page, make(before(3600), "path:/one", ALL))
    assert page.changed and len(files(config_home)) == 1
    page.undo_button.click()
    assert files(config_home) == [] and page.login.key == "netrc"


def test_scrolling_does_not_change_how_to_log_in(many):  # noqa: F811
    a = many("one", start=False)
    page = a.window.settings.folders.pages[a.folders[0]]
    a.window.show()
    a.window.show_tab(a.window.settings, a.folders[0])
    box = page.login.method
    box.setCurrentIndex(1)
    page.load()                                               # as if it was saved
    index = box.currentIndex()
    middle = box.rect().center()
    for step in (120, -120):
        event = QWheelEvent(QPointF(middle), QPointF(box.mapToGlobal(middle)), QPoint(),
                            QPoint(0, step), Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(box, event)
        assert box.currentIndex() == index and not page.changed


# ---- in Status, and notifications ----

def test_replace_an_expired_macaroon(many, tmp_path):  # noqa: F811
    a = many("one", start=False)
    folder, card = a.folders[0], a.window.cards[0]
    path = tmp_path / "m"
    write(path, make(before(-5), "path:/one", ALL))
    Config(remote_root="/one", tokenfile=str(path), **FAST).save(folder.root)
    working, starts = folder._make_syncer, []

    def make_syncer(root):
        starts.append(root)
        macaroon.TokenFile(str(path)).validate()
        return working(root)
    folder._make_syncer = make_syncer
    folder.start()
    assert wait_for(lambda: folder.status.phase is Phase.AUTH and not folder.running)
    assert "expired on" in card.macaroon.text() and not card.macaroon_button.isHidden()
    assert card.details.isHidden()                            # not twice
    [(title, text, _)] = a.told
    assert title == "Can't log in to dCache" and text == card.macaroon.text()
    card.macaroon_button.click()
    d = card.paste_dialog
    d.text.setPlainText(make(before(9e6), "path:/two", ALL))
    d.ok_button.click()
    assert "can't be used for '/one'" in d.message.text()
    d.text.setPlainText(make(before(9e6), "path:/one", ALL))
    d.ok_button.click()
    assert idle(folder) and len(starts) == 2                  # without waiting for the timer
    assert "valid until" in card.macaroon.text() and card.macaroon_button.isHidden()


class AFolder(SimpleNamespace):
    __hash__ = object.__hash__


def test_warn_twice_also_after_a_restart(tmp_path):
    settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    now, told = time.time(), []
    folder = AFolder(root=tmp_path, name="x", status=Status(Phase.IDLE),
                     macaroon=macaroon.Macaroon(expires=now + 6 * DAY),
                     macaroon_warning=0)

    def look(level):
        folder.macaroon_warning = level
        Notifier(lambda *args: told.append(args), settings)._warn_about_macaroon(folder)
        return len(told)
    assert [look(n) for n in (0, 1, 1, 2, 2, 1)] == [0, 1, 1, 2, 2, 2]
    title, text, about_activity = told[0]
    assert "new macaroon" in title and "6 days left" in text and not about_activity
    folder.macaroon = macaroon.Macaroon(expires=now + 5 * DAY)       # a new one
    assert look(1) == 3


def test_the_warning_is_withdrawn_with_a_new_macaroon(tmp_path):
    settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    now, shown = time.time(), []
    folder = AFolder(root=tmp_path, name="x", status=Status(Phase.IDLE),
                     macaroon=macaroon.Macaroon(expires=now + 6 * DAY),
                     macaroon_warning=1)

    def show(title, text, about_activity):
        shown.append(text)
        return lambda: shown.remove(text)
    notifier = Notifier(show, settings)
    notifier._warn_about_macaroon(folder)
    assert len(shown) == 1
    folder.macaroon, folder.macaroon_warning = macaroon.Macaroon(expires=now + 120), 2
    notifier._warn_about_macaroon(folder)
    assert len(shown) == 1 and "2 minutes left" in shown[0]
    folder.macaroon, folder.macaroon_warning = macaroon.Macaroon(expires=now + 90 * DAY), 0
    notifier._warn_about_macaroon(folder)
    assert not shown
