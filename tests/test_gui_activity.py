"""The Activity tab, the question about many deletions, and notifications."""

from __future__ import annotations

import time

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QPoint  # noqa: E402

from dcache_sync.gui import activity  # noqa: E402
from dcache_sync.gui.activity import Row, Rows  # noqa: E402
from dcache_sync.status import Activity, MassDelete, Phase, Problem, Status  # noqa: E402

from test_gui import app, button, wait_for  # noqa: E402, F401


def cells(model, column):
    return [row.cells[column] for row in model.rows]


def idle(a):
    return wait_for(lambda: a.folders[0].status.phase is Phase.IDLE)


@pytest.fixture
def told(app):  # noqa: F811
    """Makes an app, and records its notifications."""
    def make(**kwargs):
        a = app(start=False, **kwargs)
        a.told = []
        a.tray.notify = lambda *args: a.told.append(args)
        a.folders[0].start()
        return a
    return make


# ---- the Activity tab ----

def test_changes_are_listed_newest_first(app):  # noqa: F811
    a = app(files=2)
    root, tab = a.folders[0].root, a.window.activity
    assert idle(a) and wait_for(lambda: len(tab.changes.rows) == 2)
    assert set(cells(tab.changes, 1)) == {"Uploaded"} and tab.problems_part.isHidden()
    (root / "0.txt").rename(root / "new name.txt")
    assert wait_for(lambda: len(tab.changes.rows) == 3)
    assert tab.changes.rows[0].cells[1:3] == ("Renamed in dCache", "0.txt → new name.txt")
    (root / "1.txt").unlink()
    assert wait_for(lambda: len(tab.changes.rows) == 4)
    assert tab.changes.rows[0].cells[1:4] == ("Deleted in dCache", "1.txt", "")
    assert tab.changes.rows[-1].cells[3] == "0.0 kB"


def test_what_is_not_synced(app):  # noqa: F811
    a = app(files=1, start=False)
    a.remote.write("raw.tar", b"on tape", online=False)
    a.folders[0].start()
    card, tab = a.window.cards[0], a.window.activity
    assert idle(a) and [r.cells[0] for r in tab.problems.rows] == ["raw.tar"]
    assert "tape" in tab.problems.rows[0].cells[1] and not tab.problems_part.isHidden()
    assert tab.problems_title.text() == "1 file or folder not synced"
    assert not card.show_button.isHidden() and card.delete_button.isHidden()
    card.show_button.click()
    assert a.window.currentWidget() is tab
    a.remote.files["raw.tar"]["online"] = True          # staged
    (a.folders[0].root / "x").write_text("x")
    a.folders[0]._watcher.queue.put("")                 # something changed in dCache
    assert wait_for(lambda: not tab.problems.rows)
    assert tab.problems_part.isHidden() and card.show_button.isHidden()


def test_a_file_that_fails_is_listed(app, monkeypatch):  # noqa: F811
    from dcache_sync.watch import Watcher
    monkeypatch.setattr(Watcher, "RETRY_DELAYS", ())
    a = app(files=2, start=False)
    put = a.remote.put

    def refuse(local_path, rel):
        if "0.txt" in rel:
            raise PermissionError("not allowed")
        put(local_path, rel)
    a.remote.put = refuse
    a.folders[0].start()
    assert idle(a)
    assert a.folders[0].problems == (Problem("0.txt", "not allowed", True),)
    assert a.window.activity.problems.rows[0].bold
    assert "Activity tab" in a.window.cards[0].details.text()


def test_the_list_does_not_grow_for_ever(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(activity, "MAX_ROWS", 10)
    model = Rows(["File"])
    for i in range(8):
        model.add_on_top([Row((f"{i}-{j}",)) for j in range(3)])
    assert model.rowCount() == 10 and model.rows[0].cells == ("7-0",)
    model.add_on_top([Row((str(i),)) for i in range(50)])
    assert cells(model, 0) == [str(i) for i in range(10)]


def test_reading_older_changes(app):  # noqa: F811
    """They stay in view when there are new ones."""
    a = app(start=False)
    a.window.show()
    a.window.show_tab(a.window.activity)
    tab, folder = a.window.activity, a.folders[0]

    def add(kind, n):
        folder._new.extend(Activity(kind, f"{i}.txt") for i in range(n))
        folder._refresh()
        QCoreApplication.processEvents()

    def first():
        return tab.changes.rows[tab.changes_view.indexAt(QPoint(5, 5)).row()].cells[1:3]
    add("upload", 500)
    add("download", 5)
    assert first() == ("Downloaded", "4.txt") and tab.newest_button.isHidden()
    tab._bar.setValue(40)
    before = first()
    add("download", 100)
    assert first() == before and before[0] == "Uploaded" and not tab.newest_button.isHidden()
    tab.newest_button.click()
    assert first() == ("Downloaded", "99.txt") and tab.newest_button.isHidden()


def test_time_of_a_change():
    assert len(activity.clock(time.time())) == 8
    assert activity.clock(time.time() - 3 * 86400).count("-") == 2


# ---- many deletions ----

def many_deleted(a, monkeypatch=None):
    """All 30 files disappear here."""
    assert idle(a) and len(a.remote.files) == 30
    a.folders[0].pause()
    assert wait_for(lambda: a.folders[0].status.phase is Phase.PAUSED)
    for f in a.folders[0].root.glob("*.txt"):
        f.unlink()
    a.folders[0].resume()
    assert wait_for(lambda: a.folders[0].status.phase is Phase.CONFIRM)
    card = a.window.cards[0]
    assert "30 files disappeared from this computer" in card.details.text()
    assert not card.delete_button.isHidden() and not card.restore_button.isHidden()
    return card


def test_delete_them(app):  # noqa: F811
    a = app(files=30)
    card = many_deleted(a)
    a.folders[0].remote_trash = None                     # it can't be undone
    card.delete_button.click()
    assert card.box.text() == "Delete 30 files in dCache?"
    button(card.box, "Cancel").click()                  # that's also the default
    assert wait_for(lambda: card.box is None) and card.delete_button.isEnabled()
    assert len(a.remote.files) == 30
    card.delete_button.click()
    button(card.box, "Delete").click()
    assert not card.delete_button.isEnabled()
    assert wait_for(lambda: not a.remote.files) and idle(a)
    assert card.delete_button.isHidden() and card.box is None


def test_restore_them(app):  # noqa: F811
    a = app(files=30)
    card = many_deleted(a)
    card.restore_button.click()
    root = a.folders[0].root
    assert wait_for(lambda: len(list(root.glob("*.txt"))) == 30) and idle(a)
    assert len(a.remote.files) == 30


def test_show_which_files(app):  # noqa: F811
    a = app(files=30)
    card = many_deleted(a)
    a.folders[0].remote_trash = None                     # it can't be undone
    card.show_button.click()
    dialog = card.dialog
    assert len(dialog.model.rows) == 30
    assert dialog.model.rows[0].cells == ("0.txt", "in dCache")
    assert not dialog.delete_button.isDefault() and not dialog.delete_button.autoDefault()
    dialog.delete_button.click()
    button(card.box, "Delete").click()
    assert wait_for(lambda: not a.remote.files and card.dialog is None)


def test_dialog_closes_when_the_files_are_back(app):  # noqa: F811
    a = app(files=30)
    card = many_deleted(a)
    card.show_button.click()
    card.dialog.delete_button.click()
    for i in range(30):
        (a.folders[0].root / f"{i}.txt").write_text(f"file {i}")
    assert idle(a) and wait_for(lambda: card.dialog is None and card.box is None)
    assert len(a.remote.files) == 30


def test_more_files_disappeared_meanwhile(app):  # noqa: F811
    """The answer is only about the files that were shown."""
    a = app(files=30)
    card = many_deleted(a)
    question = a.folders[0].status.question
    fewer = MassDelete(question.in_dcache[:20], (), 30)
    a.folders[0].answer(fewer, True)
    assert wait_for(lambda: a.folders[0].answered is None
                    and a.folders[0].status.phase is Phase.CONFIRM)
    assert len(a.remote.files) == 30 and card.delete_button.isEnabled()


@pytest.mark.parametrize("trash, in_dcache", [("/trash", 30), (None, 0)])
def test_no_second_question_if_it_can_be_undone(app, trash, in_dcache):  # noqa: F811
    a = app(start=False)
    folder, card, answers = a.folders[0], a.window.cards[0], []
    folder.remote_trash = trash
    folder.answer = lambda *args: answers.append(args)
    files = tuple(f"{i}" for i in range(30))
    question = MassDelete(files[:in_dcache], files[in_dcache:], 30)
    folder._set_status(Status(Phase.CONFIRM, question=question))
    card.delete_button.click()
    assert card.box is None and answers == [(question, True)]


# ---- notifications ----

def test_notification_of_a_problem_comes_once(told):
    a = told(files=1)
    folder = a.folders[0]
    assert idle(a) and not a.told
    for message in ("expired", "still expired"):
        folder._set_status(Status(Phase.AUTH, message))
    folder._set_status(Status(Phase.SCANNING))
    folder._set_status(Status(Phase.AUTH, "expired"))
    assert a.told == [("Can't log in to dCache", "expired", False)]
    folder._set_status(Status(Phase.IDLE))
    folder._set_status(Status(Phase.AUTH, "again"))
    assert len(a.told) == 2


def test_notification_of_many_deletions(told):
    a = told(files=30)
    many_deleted(a)
    assert [t[0] for t in a.told] == ["Many files would be deleted"]
    a.folders[0]._watcher.queue.put("full")              # another round, same question
    time.sleep(0.3)
    assert wait_for(lambda: a.folders[0].status.phase is Phase.CONFIRM) and len(a.told) == 1


def test_notification_of_a_conflict(told):
    a = told(files=1)
    assert idle(a)
    root, tab = a.folders[0].root, a.window.activity
    a.folders[0].pause()
    assert wait_for(lambda: a.folders[0].status.phase is Phase.PAUSED)
    (root / "0.txt").write_text("changed here")
    del a.remote.files["0.txt"]
    a.remote.write("0.txt", b"changed in dCache")
    a.folders[0].resume()
    assert idle(a) and wait_for(lambda: a.told)
    (title, text, about_activity), = a.told
    assert title == "Conflict" and about_activity and text.startswith("0.txt was changed")
    row = next(r for r in tab.changes.rows if r.cells[1] == "Conflict")
    assert row.bold and (root / "0.txt").read_text() == "changed in dCache"
    other = a.remote.files.keys() - {"0.txt"}
    assert len(other) == 1 and other.pop() in row.cells[2]
    a.tray.details_wanted.emit(True)
    assert a.window.currentWidget() is tab and a.window.isVisible()


def test_no_notification_while_you_are_looking(told):
    a = told(files=1)
    a.window.isActiveWindow = lambda: True
    a._notify("title", "text", False)
    assert not a.told
    a._notify("Conflict", "text", True)
    assert len(a.told) == 1


def test_activity_is_not_lost_at_the_end(app):  # noqa: F811
    a = app(files=1)
    assert idle(a)
    a.folders[0]._new.append(Activity("upload", "last.txt", size=10**6))
    a.stop_now()
    assert wait_for(lambda: a.quits)
    assert a.window.activity.changes.rows[0].cells[2:4] == ("last.txt", "1.0 MB")
