"""The window for emptying the trash."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("PySide6")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from dcache_sync.config import Config  # noqa: E402

from test_gui import wait_for  # noqa: E402
from test_gui_folders import many  # noqa: E402, F401


@pytest.fixture
def window(many):  # noqa: F811
    a = many("one", start=False)
    root = a.folders[0].root
    (root / ".dcache-sync" / "trash" / "1").mkdir(parents=True)
    (root / ".dcache-sync" / "trash" / "1" / "local").write_text("x" * 3000)
    a.window._connect(Config.load(root))                 # makes the stand-in for dCache
    a.remotes["/one"].write(".dcache-sync-trash/1/b", b"x" * 2000)
    a.remotes["/one"].write("keep", b"x")
    return a


def open_dialog(a):
    a.window.cards[0].trash_action.trigger()
    dialog = a.window.trash_dialog
    assert not dialog.empty_button.isEnabled()
    assert wait_for(lambda: dialog._job is None)
    return dialog


def test_empty_both(window, monkeypatch):
    told = []
    monkeypatch.setattr(window.folders[0], "trash_emptied", lambda: told.append(1))
    d = open_dialog(window)
    assert d.in_dcache.text() == "In dCache: 1 file, 2.0 kB"
    assert d.on_computer.text() == "On this computer: 1 file, 3.0 kB"
    assert "undone" in d.message.text() and d.note.isHidden()
    d.empty_button.click()
    assert wait_for(lambda: d.message.text() == "2 files deleted.")
    assert list(window.remotes["/one"].files) == ["keep"] and not d.empty_button.isEnabled()
    assert told == [1]
    d.reject()
    d = open_dialog(window)
    assert "nothing" in d.message.text() and not d.empty_button.isEnabled()
    d.reject()


def test_empty_one_of_them(window):
    d = open_dialog(window)
    d.in_dcache.setChecked(False)
    d.empty_button.click()
    assert wait_for(lambda: d.message.text() == "1 file deleted.")
    assert ".dcache-sync-trash/1/b" in window.remotes["/one"].files
    d.reject()


def test_dcache_does_not_answer(window):
    window.window._connect = lambda config: (_ for _ in ()).throw(ConnectionError("no route"))
    d = open_dialog(window)
    assert "no route" in d.message.text() and not d.in_dcache.isEnabled()
    assert d.on_computer.isChecked() and d.empty_button.isEnabled()
    d.reject()


def test_close_while_looking(window):
    window.window.cards[0].trash_action.trigger()
    dialog = window.window.trash_dialog
    dialog.reject()
    assert dialog._job.forgotten


def test_settings(window):
    folder = window.folders[0]
    page = window.window.settings.folders.pages[folder]
    assert page.use_trash.isChecked() and page.trash.isEnabled()
    page.use_trash.setChecked(False)
    assert page.changed and not page.trash.isEnabled()
    page.save_button.click()
    assert wait_for(lambda: page.message.text() == "Saved.")
    assert Config.load(folder.root).trash_folder is None
    page.use_trash.setChecked(True)
    page.trash.setText("/mine")
    page.save_button.click()
    assert wait_for(lambda: Config.load(folder.root).trash_folder == "/mine")
    d = open_dialog(window)
    assert "'/mine'" in d.note.text() and not d.note.isHidden()
    d.reject()
