"""The window for emptying the trash."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("PySide6")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from dcache_sync.config import Config  # noqa: E402

from test_gui import button, wait_for  # noqa: E402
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
    assert not dialog.delete_button.isEnabled() and not dialog.restore_button.isEnabled()
    assert ready(dialog)
    return dialog


def ready(dialog):
    return wait_for(lambda: dialog._job is None)


def rows(dialog):
    return [row.cells for row in dialog.model.rows]


def test_show_and_empty_both(window, monkeypatch):
    told = []
    monkeypatch.setattr(window.folders[0], "trash_changed", lambda restored: told.append(restored))
    d = open_dialog(window)
    assert rows(d) == [("b", "1", "2.0 kB", "In dCache"),
                       ("local", "1", "3.0 kB", "On this computer")]
    assert d.message.text().startswith("2 files, 5.0 kB") and d.note.isHidden()
    assert d.delete_button.text() == "Empty trash…"
    d.delete_button.click()
    assert "2 files" in d.box.text() and "undone" in d.box.informativeText()
    button(d.box, "Cancel").click()
    assert len(window.remotes["/one"].files) == 2 and d.box is None
    d.delete_button.click()
    button(d.box, "Delete").click()
    assert ready(d) and d.message.text() == "2 files deleted.\nThere are no files here."
    assert list(window.remotes["/one"].files) == ["keep"] and not d.delete_button.isEnabled()
    assert not (window.folders[0].root / ".dcache-sync" / "trash").exists()
    assert told == [False]
    d.reject()


def test_delete_only_what_is_shown_or_selected(window):
    d = open_dialog(window)
    d.where.setCurrentIndex(2)
    assert d.delete_button.text() == "Delete all shown…" and len(rows(d)) == 1
    d.delete_button.click()
    button(d.box, "Delete").click()
    assert ready(d) and d.message.text().startswith("1 file deleted.")
    assert ".dcache-sync-trash/1/b" in window.remotes["/one"].files
    d.where.setCurrentIndex(0)
    window.remotes["/one"].write(".dcache-sync-trash/1/c", b"x")
    d._look()
    assert ready(d) and len(rows(d)) == 2
    d.view.setCurrentIndex(d.model.index(1, 0))
    assert d.delete_button.text() == "Delete selected…"
    assert "Selected: 1 file," in d.message.text()
    d.delete_button.click()
    button(d.box, "Delete").click()
    assert ready(d) and [r[0] for r in rows(d)] == ["b"]
    d.reject()


def test_restore(window):
    folder = window.folders[0]
    d = open_dialog(window)
    assert not d.restore_button.isEnabled()
    d.search.setText("LOC")
    assert [r[0] for r in rows(d)] == ["local"]
    d.search.clear()
    d.view.selectAll()
    d.restore_button.click()
    assert not d.view.isEnabled()
    assert ready(d) and d.message.text().startswith("2 files restored.") and not rows(d)
    assert (folder.root / "local").exists()
    assert sorted(window.remotes["/one"].files) == ["b", "keep"]
    d.reject()


def test_dcache_does_not_answer(window):
    window.window._connect = lambda config: (_ for _ in ()).throw(ConnectionError("no route"))
    d = open_dialog(window)
    assert "no route" in d.message.text() and [r[0] for r in rows(d)] == ["local"]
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


def test_looking_updates_the_status(window):
    """Someone has restored a file with another client."""
    folder, card = window.folders[0], window.window.cards[0]
    folder.start()
    assert wait_for(lambda: "2.0 kB in the trash" in card.space.text())
    del window.remotes["/one"].files[".dcache-sync-trash/1/b"]
    d = open_dialog(window)
    assert wait_for(lambda: "trash" not in card.space.text())
    d.reject()


def test_a_failed_look_does_not_change_the_status(window):
    folder, card = window.folders[0], window.window.cards[0]
    folder.start()
    assert wait_for(lambda: "2.0 kB in the trash" in card.space.text())
    window.window._connect = lambda config: (_ for _ in ()).throw(ConnectionError("no route"))
    d = open_dialog(window)
    assert "no route" in d.message.text() and "2.0 kB in the trash" in card.space.text()
    d.reject()
