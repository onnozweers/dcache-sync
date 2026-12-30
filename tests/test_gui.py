"""The window and tray icon, without a screen."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from dataclasses import replace

import pytest

pytest.importorskip("PySide6")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QCoreApplication, QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from dcache_sync.config import Config  # noqa: E402
from dcache_sync.gui import folder as folder_module  # noqa: E402
from dcache_sync.gui import icons, texts  # noqa: E402
from dcache_sync.gui.app import App  # noqa: E402
from dcache_sync.gui.tray import Tray  # noqa: E402
from dcache_sync.lock import FolderLock  # noqa: E402
from dcache_sync.progress import Progress  # noqa: E402
from dcache_sync.status import (  # noqa: E402
    Contents, Limit, MassDelete, Phase, ProgressInfo, Space, Status,
)
from dcache_sync.sync import Syncer  # noqa: E402

from test_status import Remote  # noqa: E402


def wait_for(condition, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QCoreApplication.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def app(tmp_path):
    """An App with one folder, that syncs with an in-memory dCache."""
    QApplication.instance() or QApplication([])
    made = []

    def make(files=0, transfers=2, has_tray=True, start=True, make_syncer=None):
        root = tmp_path / "box"
        root.mkdir()
        config = Config(remote_root="/x", settle_time=0, debounce=0.05, transfers=transfers,
                        small_transfers=transfers)
        config.save(root)
        for i in range(files):
            (root / f"{i}.txt").write_text(f"file {i}")
        time.sleep(0.01)
        remote = Remote()
        settings = QSettings(str(tmp_path / "gui.ini"), QSettings.Format.IniFormat)
        a = App(root, make_syncer or (lambda r: Syncer(r, Config.load(r), remote)), settings)
        a.has_tray = has_tray
        a.build()
        a.remote, a.quits = remote, []
        a.qt = type("Qt", (), {"quit": lambda self: a.quits.append(True)})()
        made.append(a)
        if start:
            a.folders[0].start()
        return a
    yield make
    for a in made:
        a.remote.finish.set()
        a.stop_now()
        assert wait_for(lambda: not a.folders[0].running)
        if a.question is not None:
            a.question.reject()
        a._force.stop()
        a.window.hide()


def busy(a, files):
    """Wait until that many transfers hang, and the window knows it."""
    assert wait_for(lambda: a.remote.hanging == files)
    a.folders[0]._refresh()
    assert a.folders[0].busy_files == files


def button(box, start):
    return next(b for b in box.buttons() if b.text().replace("&", "").startswith(start))


# ---- texts and icons ----

def test_every_phase_has_a_text_and_an_icon():
    QApplication.instance() or QApplication([])
    for phase in Phase:
        status = Status(phase, "reason")
        assert texts.title(status)
        assert not icons.status_icon(status).isNull()
    assert texts.title(Status(Phase.IDLE, errors=1)) == "1 file could not be synced"
    assert texts.title(Status(Phase.IDLE, errors=2)) == "2 files could not be synced"
    assert "certificate" in texts.details(Status(Phase.ERROR, "bad certificate"), None)


def test_not_up_to_date_when_something_has_changed():
    status = Status(Phase.IDLE, errors=1, pending=True)
    assert texts.title(status) == "Looking for changes"
    assert texts.details(replace(status, errors=0), None) == ""
    assert icons.look(status) == icons.look(Status(Phase.SCANNING))
    assert icons.severity(status) > icons.severity(Status(Phase.IDLE))


def test_changes_during_a_round_are_shown(app):
    pytest.importorskip("watchdog")
    a = app(files=2, start=False)
    folder, remote = a.folders[0], a.remote
    config = Config.load(folder.root)
    config.debounce = 1.5
    config.save(folder.root)
    remote.hang = True
    folder.start()
    assert wait_for(lambda: remote.hanging)
    (folder.root / "later.txt").write_text("x")
    time.sleep(0.2)
    remote.hang = False
    remote.finish.set()
    assert wait_for(lambda: folder.status.phase is Phase.IDLE)
    assert folder.status.pending and "later.txt" not in remote.files
    assert a.window.cards[0].title.text() == "Looking for changes"
    assert wait_for(lambda: folder.status.phase is Phase.IDLE and not folder.status.pending)
    assert "later.txt" in remote.files and a.window.cards[0].title.text() == "Up to date"


def test_texts_with_numbers():
    p = ProgressInfo("upload", 3, 45_000_000_000, 10, 500_000_000_000, 26e6, 17_500, 2, 31)
    assert texts.details(Status(Phase.SYNCING), p) == (
        "Uploading 4 of 10 files, 45.0 GB of 500.0 GB, 26.0 MB/s, about 4 h 52 min left")
    assert texts.details(Status(Phase.SYNCING), p, True) == "2 files, about 30 seconds"
    p = ProgressInfo("mkdir_remote", 312, 312, 1675, 1675, 7.75, 176, 1, 0.1)
    assert texts.details(Status(Phase.SYNCING), p) == (
        "Creating folders in dCache: 312 of 1,675, about 3 minutes left")
    assert texts.duration(1) == "5 seconds" and texts.duration(61) == "1 minute"
    question = MassDelete(("a", "b"), ("c",), 10)
    assert texts.details(Status(Phase.CONFIRM, question=question), None).startswith(
        "Nothing was deleted yet. 2 files disappeared from this computer. "
        "1 file disappeared from dCache.")


def test_the_most_serious_status_wins():
    order = [Status(Phase.IDLE), Status(Phase.PAUSED), Status(Phase.SYNCING),
             Status(Phase.OFFLINE), Status(Phase.IDLE, errors=1), Status(Phase.AUTH)]
    assert sorted(order, key=icons.severity) == order


# ---- syncing ----

def test_status_is_shown(app):
    a = app(files=3)
    card = a.window.cards[0]
    assert wait_for(lambda: card.title.text() == "Up to date")
    assert len(a.remote.files) == 3
    assert "Up to date" in a.tray.toolTip() and a.tray.state.text() == "Up to date"
    assert card.remote.text() == "dCache: /x" and card.bar.isHidden()


def test_contents_text():
    status = Status(Phase.IDLE, skipped=1, contents=Contents(4196, 1, 519_547_919))
    assert texts.contents(status) == "Locally: 4,196 files, 1 folder, 519.5 MB"
    for other in (Status(Phase.IDLE), replace(status, pending=True), replace(status, errors=1),
                  replace(status, phase=Phase.SCANNING)):
        assert texts.contents(other) == ""


def test_contents_are_shown_when_up_to_date(app):
    a = app(files=3, start=False)
    folder, card = a.folders[0], a.window.cards[0]
    (folder.root / "sub" / "empty").mkdir(parents=True)
    (folder.root / "sub" / "big").write_bytes(b"x" * 5_000)
    assert card.contents.isHidden()
    folder.start()
    assert wait_for(lambda: card.contents.text() == "Locally: 4 files, 2 folders, 5.0 kB")
    assert not card.contents.isHidden() and card.title.text() == "Up to date"
    card.pause_button.click()
    assert wait_for(lambda: card.title.text() == "Paused")
    assert card.contents.isHidden()
    (folder.root / "sub" / "big").unlink()
    card.pause_button.click()
    assert wait_for(lambda: card.contents.text() == "Locally: 3 files, 2 folders, 0.0 kB")


def test_space_text():
    status = Status(Phase.IDLE, contents=Contents(1, 1, 1))
    space = Space((Limit("user", 997_900_000_000, 10**12), Limit("group", 10**13, 10**14),
                   Limit("poolgroup", 117 * 10**12, 120 * 10**12)))
    assert texts.space(status, space) == "about 997.9 GB available (your quota)"
    assert texts.space(status, None) == "" == texts.space_details(None)
    assert texts.space(replace(status, phase=Phase.FULL), space)
    assert not texts.space(replace(status, phase=Phase.OFFLINE), space)
    assert not texts.space(replace(status, errors=1), space)
    lines = texts.space_details(space).split("\n")
    assert lines[0] == "Your quota: 997.9 GB of 1.0 TB available"
    assert len(lines) == 4 and "many hours" in lines[3]
    tape = Space((Limit("poolgroups", 0, 10**12),), tape=True)
    assert texts.space(status, tape) == "no space available (poolgroups)"
    assert texts.space_details(tape).endswith("written to tape.")


def test_space_is_shown(app):
    a = app(files=1, start=False)
    folder, card = a.folders[0], a.window.cards[0]
    a.remote.space = lambda: Space((Limit("group", 5 * 10**9, 10**12),))
    folder.start()
    assert wait_for(lambda: card.space.text() == "In dCache: about 5.0 GB available (group quota)")
    assert not card.space.isHidden() and "Group quota" in card.space.toolTip()
    folder.pause()
    assert wait_for(lambda: card.title.text() == "Paused") and card.space.isHidden()


def test_the_trash_is_shown_with_a_link(app):
    a = app(files=1, start=False)
    folder, card, wanted = a.folders[0], a.window.cards[0], []
    card.trash_wanted.connect(lambda: wanted.append(1))
    a.remote.write(".dcache-sync-trash/1/b", b"x" * 2000)
    folder.start()
    link = '<a href="trash">2.0 kB in the trash</a>'
    assert wait_for(lambda: card.space.text() == f"In dCache: {link}")     # the space is not known
    assert "1 file," in card.space.toolTip()
    folder._watcher.space = Space((Limit("group", 5 * 10**9, 10**12),))
    assert wait_for(lambda: card.space.text()
                    == f"In dCache: about 5.0 GB available (group quota) · {link}")
    card.space.linkActivated.emit("trash")
    assert wanted == [1]
    del a.remote.files[".dcache-sync-trash/1/b"]
    folder.trash_changed()
    assert wait_for(lambda: "trash" not in card.space.text())


def test_progress_is_shown(app):
    a = app(files=5, start=False)
    a.remote.hang = True
    a.folders[0].start()
    busy(a, 2)
    card = a.window.cards[0]
    assert wait_for(lambda: card.title.text() == "Syncing") and not card.bar.isHidden()
    assert card.details.text().startswith("Uploading 1 of 5 files")
    assert card.stop_button.isHidden()


def test_no_bar_without_a_total(app):
    a = app(start=False)
    folder, card = a.folders[0], a.window.cards[0]
    folder.progress = ProgressInfo("read", 5, 7_000_000, None, None, 1e6, None)
    folder.status = Status(Phase.SCANNING)
    card.refresh()
    assert card.bar.isHidden()
    assert card.details.text() == "Reading: 5 files, 7.0 MB, 1.0 MB/s"


def test_waiting_text():
    p = ProgressInfo("upload", 3, 400, 10, 1000, 0.0, None, 2, None, 0.4, 2, 60.0)
    text = "Waiting for dCache to confirm 2 files (1 minute so far)"
    assert texts.finish_time(p) == text and texts.progress_text(p).split("\n")[1] == text
    assert "Waiting" not in texts.progress_text(replace(p, busy_files=3))


def test_busy_text():
    p = ProgressInfo("upload", 3, 400, 10, 1000, 0.0, None, 1, None, 0.4, 0, 0.0, 1, 12)
    assert texts.details(Status(Phase.SYNCING), p).split("\n")[1] == (
        "dCache is busy, with 12 transfers waiting; transferring one file at a time.")
    assert texts.busy(replace(p, at_a_time=2, queued=0)) == (
        "dCache is busy; transferring at most 2 files at a time.")
    assert texts.busy(replace(p, at_a_time=None)) == ""


def test_progress_of_making_folders(app):
    a = app(start=False)
    gate = threading.Event()
    mkdir = a.remote.mkdir
    a.remote.mkdir = lambda rel: (rel == "d2" and gate.wait(5), mkdir(rel))
    for i in range(4):
        (a.folders[0].root / f"d{i}").mkdir()
    a.folders[0].start()
    card = a.window.cards[0]
    assert wait_for(lambda: len(a.remote.dirs) >= 2 and a.folders[0].progress is not None
                    and a.folders[0].progress.files == card.bar.value() / 250 > 0)
    assert card.bar.maximum() == 1000 and card.bar.value() < 1000
    assert card.details.text().startswith("Creating folders in dCache")
    a.quit()                                 # nothing to finish, so no question
    assert a.question is None
    gate.set()
    assert wait_for(lambda: a.quits)


def test_pause_and_resume(app):
    a = app(files=2)
    card = a.window.cards[0]
    assert wait_for(lambda: card.title.text() == "Up to date")
    card.pause_button.click()
    assert wait_for(lambda: card.title.text() == "Paused")
    assert card.pause_button.text() == "Resume" and a.tray.pause.text() == "Resume"
    a.tray.pause.trigger()
    assert wait_for(lambda: card.title.text() == "Up to date")
    assert a.tray.pause.text() == "Pause"


def test_pausing_before_it_has_started(app):
    gate, made = threading.Event(), []

    def slowly(root):
        assert gate.wait(5)
        made.append(Syncer(root, Config.load(root), Remote()))
        return made[-1]
    a = app(files=1, make_syncer=slowly)
    a.toggle_pause(a.folders)
    gate.set()
    assert wait_for(lambda: a.folders[0].status.phase is Phase.PAUSED and made)
    time.sleep(0.2)
    assert not made[0].remote.files


# ---- finishing the current files ----

@pytest.mark.parametrize("answer", ["Finish 2 files", "Stop now", "Keep syncing"])
def test_question_when_quitting(app, answer):
    a = app(files=6, start=False)
    a.remote.hang = True
    a.folders[0].start()
    busy(a, 2)
    a.tray.quit_wanted.emit()
    assert a.question is not None
    button(a.question, answer).click()
    assert wait_for(lambda: a.question is None)
    if answer == "Stop now":
        assert wait_for(lambda: a.quits) and not a.remote.files
        return
    if answer == "Keep syncing":
        assert not a.folders[0].finishing and a.folders[0].status.phase is Phase.SYNCING
        a.remote.finish.set()
        assert wait_for(lambda: len(a.remote.files) == 6 and not a.quits)
        return
    card = a.window.cards[0]
    assert wait_for(lambda: card.title.text() == "Finishing the current files")
    assert not card.stop_button.isHidden() and a.tray.stop.isVisible() and not a.quits
    a.remote.finish.set()
    assert wait_for(lambda: a.quits) and len(a.remote.files) == 2


def test_stop_now_after_all(app):
    a = app(files=6, start=False)
    a.remote.hang = True
    a.folders[0].start()
    busy(a, 2)
    a.window.cards[0].pause_button.click()
    button(a.question, "Finish").click()
    card = a.window.cards[0]
    assert wait_for(lambda: not card.stop_button.isHidden())
    card.stop_button.click()
    assert wait_for(lambda: card.title.text() == "Paused")
    assert not a.remote.files and not a.quits


def test_no_question_if_it_is_quick(app, monkeypatch):
    a = app(files=6, start=False)
    a.remote.hang = True
    a.folders[0].start()
    busy(a, 2)
    info = a.folders[0].progress
    quick = ProgressInfo(info.kind, 0, 1, 6, 40, 1e6, 3, 2, 2.5)
    monkeypatch.setattr(Progress, "info", lambda self: quick)
    a.folders[0]._refresh()
    a.quit()
    assert a.question is None and a.folders[0].finishing
    a.remote.finish.set()
    assert wait_for(lambda: a.quits) and len(a.remote.files) == 2


def test_quitting_when_idle_or_paused(app):
    a = app(files=1)
    assert wait_for(lambda: a.folders[0].status.phase is Phase.IDLE)
    a.toggle_pause(a.folders)
    assert wait_for(lambda: a.folders[0].status.phase is Phase.PAUSED)
    a.quit()
    assert a.question is None and wait_for(lambda: a.quits)


# ---- the window ----

@pytest.mark.parametrize("has_tray", [True, False])
def test_closing_the_window(app, has_tray):
    a = app(files=1, has_tray=has_tray)
    a.window.bring_up()
    assert wait_for(lambda: a.folders[0].status.phase is Phase.IDLE)
    a.window.close()
    if has_tray:
        assert not a.window.isVisible() and not a.quits
        assert a.folders[0].running          # syncing goes on
        a.tray.open_wanted.emit()
        assert a.window.isVisible()
    else:
        assert wait_for(lambda: a.quits)


def test_folder_is_remembered(app, tmp_path):
    a = app(start=False)
    later = App(None, a.make_syncer, a.settings)
    later.build()
    assert [f.root for f in later.folders] == [tmp_path / "box"]


def test_no_folder_yet(tmp_path):
    a = App(None, None, QSettings(str(tmp_path / "x.ini"), QSettings.Format.IniFormat))
    a.build()
    assert not a.folders and not a.window.cards
    tray = Tray([])
    assert tray.state.text() == "No folder to sync" and not tray.pause.isEnabled()


# ---- problems at the start ----

def test_waits_for_a_watch_in_a_terminal(app, tmp_path, monkeypatch):
    monkeypatch.setattr(folder_module, "RETRY", 0.1)
    a = app(files=1, start=False)
    card = a.window.cards[0]
    with FolderLock(a.folders[0].root):
        a.folders[0].start()
        assert wait_for(lambda: "already running" in card.details.text())
        assert card.title.text() == "Something is wrong"
    assert wait_for(lambda: card.title.text() == "Up to date")


def test_two_instances(tmp_path):
    """The second one makes the first one show its window, and ends."""
    a = App(None, None, QSettings(str(tmp_path / "x.ini"), QSettings.Format.IniFormat))
    name = f"test-{os.getpid()}"
    code = ("import getpass, sys; getpass.getuser = lambda: sys.argv[1]\n"
            "from dcache_sync.gui.app import App\n"
            "a = App(None, None); print(a._other_instance())")
    env = {**os.environ, "XDG_CONFIG_HOME": str(tmp_path)}
    import getpass
    original, getpass.getuser = getpass.getuser, lambda: name
    try:
        assert not a._other_instance()
        a.build()
        a.window.hide()
        other = subprocess.Popen([sys.executable, "-c", code, name], env=env,
                                 stdout=subprocess.PIPE, text=True)
        assert wait_for(lambda: other.poll() is not None)
        assert other.communicate()[0].strip() == "True"
        assert wait_for(a.window.isVisible)
    finally:
        getpass.getuser = original
        a.server.close()
        a.window.hide()


def test_command_without_pyside(monkeypatch, capsys):
    from dcache_sync.gui.app import main

    monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", None)
    assert main([]) == 2
    assert "pip install 'dcache-sync[gui]'" in capsys.readouterr().err
