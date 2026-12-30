"""Adding, removing and choosing folders, the settings and the log."""

from __future__ import annotations

import logging
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from dcache_sync import setup  # noqa: E402
from dcache_sync import __version__  # noqa: E402
from dcache_sync.config import Config  # noqa: E402
from dcache_sync.context import current_folder, inherit, set_folder  # noqa: E402
from dcache_sync.gui import log as log_module  # noqa: E402
from dcache_sync.gui.app import App  # noqa: E402
from dcache_sync.gui.log import Entry, LogTab, Store, file_handler, read_back  # noqa: E402
from dcache_sync.remote import parallel_map  # noqa: E402
from dcache_sync.status import Phase  # noqa: E402
from dcache_sync.sync import Syncer  # noqa: E402

from test_gui import button, wait_for  # noqa: E402
from test_status import Remote  # noqa: E402

FAST = {"settle_time": 0, "debounce": 0.05, "transfers": 2, "small_transfers": 2}


@pytest.fixture
def many(tmp_path, monkeypatch):
    """An App that finds dCache folders by their path; "/new" doesn't exist yet."""
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(Config, "settle_time", 0)
    apps, remotes = [], {}

    def remote_for(config):
        if config.tokenfile == "/wrong":
            raise RuntimeError("the token has expired")
        if config.remote_root not in remotes:
            remotes[config.remote_root] = Remote()
        remote = remotes[config.remote_root]
        remote.username = lambda: "homer"
        if config.remote_root == "/new" and not remote.calls:
            remote.dirs.clear()
        return remote

    def make(*names, start=True):
        for name in names:
            root = tmp_path / name
            root.mkdir()
            Config(remote_root=f"/{name}", api="https://x/api/v1", netrc="", **FAST).save(root)
        settings = QSettings(str(tmp_path / "gui.ini"), QSettings.Format.IniFormat)
        settings.setValue("folders", [str(tmp_path / n) for n in names])
        a = App(None, lambda r: Syncer(r, Config.load(r), remote_for(Config.load(r))),
                settings, remote_for)
        a.has_tray = True
        a.build()
        a.remotes, a.quits, a.told = remotes, [], []
        a.qt = type("Qt", (), {"quit": lambda self: a.quits.append(True)})()
        a.tray.notify = lambda *args: a.told.append(args)
        apps.append(a)
        if start:
            for f in a.folders:
                f.start()
        return a
    yield make
    for a in apps:
        for r in remotes.values():
            r.finish.set()
        a.stop_now()
        assert wait_for(lambda: not any(f.running for f in a.folders))
        a._force.stop()
        a.window.hide()


def idle(*folders):
    return wait_for(lambda: all(f.status.phase is Phase.IDLE for f in folders))


def cells(model, column):
    return [row.cells[column] for row in model.rows]


# ---- several folders ----

def test_two_folders(many, tmp_path):
    a = many("one", "two", start=False)
    one, two = a.folders
    for f in a.folders:
        (f.root / f"{f.root.name}.txt").write_text("x")
        f.start()
    assert idle(one, two)
    tab, w = a.window.activity, a.window
    assert wait_for(lambda: len(tab.changes.rows) == 2)
    assert set(cells(tab.changes, 4)) == {one.name, two.name}
    assert not tab.changes_view.isColumnHidden(4) and w.chooser.count() == 3
    assert w.chooser.isHidden()                         # Status shows all folders
    w.show_tab(tab, two)
    assert not w.chooser.isHidden() and cells(tab.changes, 2) == ["two.txt"]
    assert tab.changes_view.isColumnHidden(4)
    (one.root / "more.txt").write_text("x")             # not shown, but remembered
    assert wait_for(lambda: "more.txt" in a.remotes["/one"].files) and idle(one)
    assert len(tab.changes.rows) == 1
    w.chooser.setCurrentIndex(0)
    assert wait_for(lambda: len(tab.changes.rows) == 3)
    a.tray.pause_wanted.emit()
    assert wait_for(lambda: all(f.status.phase is Phase.PAUSED for f in a.folders))


def test_remove_a_folder(many, tmp_path):
    a = many("one", "two")
    one, two = a.folders
    assert idle(one, two)
    a.window.choose(one)
    a.window.cards[0].remove_wanted.emit()
    button(a.box, "Cancel").click()
    assert one.running and len(a.folders) == 2
    a.ask_remove(one)
    button(a.box, "Stop syncing").click()
    assert wait_for(lambda: a.folders == [two]) and not a.quits
    assert [c.folder for c in a.window.cards] == [two] and two.running
    assert a.settings.value("folders") in ([str(two.root)], str(two.root))
    assert Config.path_for(tmp_path / "one").is_file()  # to add it again later
    assert a.window.chooser.count() == 2 and a.window.chosen is None
    assert a.tray.open_folder.isVisible() and not a.tray.open_menu.menuAction().isVisible()


def test_a_folder_that_is_not_there_now(many, tmp_path):
    """For example on a USB disk that isn't plugged in."""
    a = many("one", start=False)
    a.settings.setValue("folders", [str(tmp_path / "usb"), str(tmp_path / "one")])
    b = App(None, a.make_syncer, a.settings, a.connect)
    b.build()
    b.folders[0].start()
    assert wait_for(lambda: b.folders[0].status.phase is Phase.ERROR)
    assert not (tmp_path / "usb").exists() and len(b.settings.value("folders")) == 2
    b.folders[0].stop()


# ---- adding a folder ----

def fill(a, local, remote, create=False):
    a.window.add_button.click()
    d = a.add_dialog
    d.local.setText(str(local))
    d.remote.setText(remote)
    d.create.setChecked(create)
    return d


def test_add_a_folder(many, tmp_path):
    a = many("one")
    remote = a.connect(Config(remote_root="/data"))
    remote.write("there.txt", b"in dCache")
    remote.write("same.txt", b"same")
    remote.write("tape.tar", b"x", online=False)
    local = tmp_path / "mine"
    local.mkdir()
    (local / "here.txt").write_text("here")
    (local / "same.txt").write_text("same")
    for f in local.iterdir():
        os.utime(f, (1e9, 1e9))
    (local / "new.txt").write_text("new")
    d = fill(a, local, "data/")
    assert d.login.api.text() == "https://x/api/v1"     # as for the other folder
    d.login.test_button.click()
    assert wait_for(lambda: d.login.result.text() == "Logged in as homer.")
    d.next_button.click()
    assert wait_for(lambda: d.pages.currentIndex() == 1)
    assert "1 file will be uploaded (0.0 kB)." in d.summary.text()
    assert "1 file will be downloaded" in d.summary.text()
    assert "Already the same on both sides: 1 file." in d.summary.text()
    assert "1 file changed just now" in d.summary.text()
    assert {r.cells[1] for r in d.model.rows} == {"here.txt", "there.txt", "tape.tar"}
    assert "here.txt" not in remote.files and not (local / "there.txt").exists()
    d.start_button.click()
    assert wait_for(lambda: a.add_dialog is None and len(a.folders) == 2)
    assert idle(a.folders[1]) and "here.txt" in remote.files and (local / "there.txt").exists()
    assert str(local) in a.settings.value("folders")


@pytest.mark.parametrize("existed", [True, False])
@pytest.mark.parametrize("when", ["preview", "back"])
def test_changing_your_mind(many, tmp_path, existed, when):
    a = many("one")
    local = tmp_path / "mine"
    if existed:
        local.mkdir()
    d = fill(a, local, "/data")
    d.next_button.click()
    assert wait_for(lambda: d.pages.currentIndex() == 1)
    assert Config.path_for(local).exists()
    if when == "back":
        d.back_button.click()
        assert d.remote.isEnabled()
    d.reject()
    assert local.exists() == existed and not (local / ".dcache-sync").exists()
    assert len(a.folders) == 1 and wait_for(lambda: a.add_dialog is None)


def test_cancel_while_it_is_busy(many, tmp_path):
    a = many("one")
    gate, remote = threading.Event(), a.connect(Config(remote_root="/data"))
    list_dir = remote.list_dir
    remote.list_dir = lambda rel: (gate.wait(5), list_dir(rel))[1]
    local = tmp_path / "mine"
    d = fill(a, local, "/data")
    d.next_button.click()
    assert wait_for(lambda: d._syncer is not None)
    d.reject()
    gate.set()
    assert wait_for(lambda: not local.exists()) and len(a.folders) == 1


def test_mistakes_when_adding(many, tmp_path):
    a = many("one")
    (tmp_path / "file").write_text("x")
    (tmp_path / "one" / "sub").mkdir()
    d = fill(a, tmp_path / "one", "/data")
    for local, message in (("", "Fill in the folder"), ("mine", "whole path"),
                           (tmp_path / "one", "in the list already"),
                           (tmp_path / "file", "That is a file"),
                           (tmp_path / "one" / "sub", "inside one another"),
                           (tmp_path, "inside one another")):
        d.local.setText(str(local))
        d.next_button.click()
        assert message in d.hint.text(), local
    d.local.setText(str(tmp_path / "mine"))
    d.remote.setText("/")
    d.next_button.click()
    assert "Fill in the folder in dCache" in d.hint.text()
    d.remote.setText("/data")
    d.login.api.setText("http://x")
    d.next_button.click()
    assert "https://" in d.hint.text()
    d.login.api.setText("https://x")
    d.login.method.setCurrentIndex(d.login.method.findData("tokenfile"))
    d.next_button.click()
    assert "token file" in d.hint.text()
    d.login.value.setText("/wrong")
    d.next_button.click()
    assert wait_for(lambda: "expired" in d.hint.text()) and d.next_button.isEnabled()
    d.login.method.setCurrentIndex(d.login.method.findData("netrc"))
    d.login.value.clear()
    d.remote.setText("/new")
    d.next_button.click()
    assert wait_for(lambda: "doesn't exist in dCache" in d.hint.text())
    assert not (tmp_path / "mine").exists()
    d.create.setChecked(True)
    d.next_button.click()
    assert wait_for(lambda: d.pages.currentIndex() == 1)
    assert d.summary.text() == "There are no files to sync yet."


def test_add_a_folder_that_was_set_up_before(many, tmp_path):
    a = many("one")
    root = tmp_path / "old"
    root.mkdir()
    Config(remote_root="/old", tokenfile="/t", transfers=1, settle_time=0).save(root)
    d = fill(a, root, "/something else")
    d.local.setText(str(tmp_path / "x"))
    assert d.remote.isEnabled()
    d.local.setText(str(root))
    assert d.remote.text() == "/old" and not d.remote.isEnabled()
    assert d.login.value.text() == "/t"
    d.next_button.click()
    assert wait_for(lambda: d.pages.currentIndex() == 1)
    d.reject()
    assert Config.load(root).transfers == 1             # not removed


def test_first_folder(many):
    a = many()
    assert not a.window.hint.isHidden()
    a.window.add_button.click()
    assert a.add_dialog.local.text().endswith("dCache")
    a.stop_now()
    assert wait_for(lambda: a.quits)


# ---- settings ----

def test_change_settings(many):
    a = many("one")
    folder, = a.folders
    assert idle(folder)
    first = folder._thread
    page = a.window.settings.folders.pages[folder]
    assert a.window.settings.folders.currentWidget() is page and not page.save_button.isEnabled()
    page.small_transfers.setValue(20)
    page.ignore.setPlainText("*.tmp\n\n secret \n")
    page.poll.setValue(7)
    assert page.changed
    page.save_button.click()
    assert wait_for(lambda: folder._thread not in (first, None)) and idle(folder)
    c = Config.load(folder.root)
    assert (c.small_transfers, c.poll_interval, c.debounce) == (20, 420, 0.05)
    assert c.ignore[-2:] == ["*.tmp", "secret"] and ".dcache-sync" in c.ignore
    assert not page.changed and page.message.text() == "Saved."
    (folder.root / "a.tmp").write_text("x")
    (folder.root / "b.txt").write_text("x")
    assert wait_for(lambda: "b.txt" in a.remotes["/one"].files)
    assert "a.tmp" not in a.remotes["/one"].files


def test_undo_changes_and_mistakes(many):
    a = many("one", start=False)
    page = a.window.settings.folders.pages[a.folders[0]]
    page.trash.setText("/one/trash")
    page.save_button.click()
    assert "can't be in the synced folder" in page.message.text() and page.changed
    page.undo_button.click()
    assert page.trash.text() == "" and not page.changed
    assert Config.load(a.folders[0].root).remote_trash is None


def test_settings_while_paused(many):
    a = many("one")
    folder, = a.folders
    assert idle(folder)
    folder.pause()
    assert wait_for(lambda: folder.status.phase is Phase.PAUSED)
    page = a.window.settings.folders.pages[folder]
    page.transfers.setValue(3)
    page.save()
    assert wait_for(lambda: not folder.running and not page.changed)
    assert folder.status.phase is Phase.PAUSED and Config.load(folder.root).transfers == 3
    folder.resume()
    assert idle(folder)


def test_folders_share_the_queue_of_a_dcache(tmp_path, monkeypatch):
    from dcache_sync.remote import AdaRemote

    def make(root):
        api = SimpleNamespace(base_url=f"https://{root.name[0]}/api")
        return SimpleNamespace(remote=AdaRemote(SimpleNamespace(_api=api), "/x"))
    a = App(None, make, QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat))
    one, two, other = (a.make_syncer(tmp_path / name).remote.slots for name in ("a1", "a2", "b"))
    assert one.movers is two.movers is not other.movers


def test_folders_share_the_speed_limit(many):
    a = many("one", "two")
    one, two = a.folders
    assert idle(one, two)
    threads = [f._thread for f in a.folders]
    page = a.window.settings.program
    assert page.upload_limit.text() == "no limit"
    page.upload_limit.setValue(500)
    page.download_limit.setValue(3)
    assert page.download_limit.value() == 10                     # the lowest
    for folder in a.folders:                                     # not started again
        limits = folder._watcher.syncer.remote.limits
        assert limits is a.limits
        assert (limits.up._rate, limits.down._rate) == (500_000, 10_000)
    assert threads == [f._thread for f in a.folders]
    # The next time:
    b = App(None, a.make_syncer, a.settings, a.connect)
    b.build()
    assert b.limits.up._rate == 500_000
    assert b.window.settings.program.upload_limit.value() == 500
    b.window.settings.program.upload_limit.setValue(0)
    assert b.limits.up._rate == 0 and int(a.settings.value("upload_limit")) == 0
    a.settings.setValue("upload_limit", "nonsense")
    assert a._saved_limits() == (0, 10)


def test_unsaved_settings_stay_when_choosing_another_folder(many):
    a = many("one", "two", start=False)
    one, two = a.folders
    tab = a.window.settings.folders
    a.window.show_tab(a.window.settings)
    assert tab.currentWidget() is tab.choose
    a.window.choose(one)
    tab.pages[one].transfers.setValue(9)
    a.window.choose(two)
    assert tab.currentWidget() is tab.pages[two] and not tab.pages[two].changed
    a.window.choose(one)
    assert tab.pages[one].transfers.value() == 9 and tab.unsaved == [one]


def test_other_dcache_folder_means_starting_anew(tmp_path):
    """Or all files would seem to have been deleted there."""
    root = tmp_path / "box"
    config = Config(remote_root="/one", settle_time=0)
    setup.save(root, config)
    (root / "a.txt").write_text("a")
    one, two = Remote(), Remote()
    s = Syncer(root, config, one)
    s.config.settle_time = s.local.settle_time = 0
    assert not s.round().report.errors
    s.close()
    config.transfers = 2
    setup.save(root, config)
    assert (root / ".dcache-sync" / "state.db").exists()
    config.remote_root = "/two"
    setup.save(root, config)
    s = Syncer(root, config, two)
    s.round()
    s.close()
    assert (root / "a.txt").exists() and "a.txt" in two.files


# ---- the log ----

@pytest.fixture
def logger():
    logger = logging.getLogger("dcache_sync.test_log")
    logger.setLevel(logging.DEBUG)
    yield logger
    logger.handlers.clear()


def test_log_tab(logger, tmp_path):
    QApplication.instance() or QApplication([])
    store = Store()
    logger.addHandler(store)
    tab = LogTab(store, [Entry("2026-12-25 10:00:00", logging.INFO, "/a", "yesterday")])

    def work(folder, level, text):
        set_folder(folder)
        logger.log(level, text)
    for args in (("/a", logging.INFO, "first"), ("/b", logging.WARNING, "careful"),
                 ("/b", logging.INFO, "fine"), ("", logging.INFO, "about\nno folder")):
        t = threading.Thread(target=work, args=args)
        t.start()
        t.join()
    tab.refresh()

    def shown():
        assert tab.view.toPlainText().splitlines() == tab.text().splitlines()
        return [line[29:] if line.startswith("20") else line for line in tab.text().splitlines()]
    assert shown() == ["yesterday", "first", "careful", "fine", "about", "no folder"]
    assert tab.view.blockCount() == 5
    tab.show_folder(None, names=True)
    assert shown()[:3] == ["[a] yesterday", "[a] first", "[b] careful"]
    tab.show_folder(Path("/b"))
    assert shown() == ["careful", "fine", "about", "no folder"]
    tab.level.setCurrentIndex(1)
    assert shown() == ["careful"]
    tab.level.setCurrentIndex(0)
    tab.search.setText("FIN")
    assert wait_for(lambda: "careful" not in tab.view.toPlainText()) and shown() == ["fine"]
    tab.save(tmp_path / "saved.log")
    assert (tmp_path / "saved.log").read_text() == tab.text()


def test_log_does_not_grow_for_ever(monkeypatch):
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(log_module, "MAX_ENTRIES", 10)
    tab = LogTab(Store(), [Entry("2026-12-25 10:00:00", 20, "", str(i)) for i in range(50)])
    assert tab.view.blockCount() <= 10 and tab.text().splitlines()[-1].endswith("49")


def test_log_file(logger, tmp_path, monkeypatch):
    monkeypatch.setattr(log_module, "FILE_SIZE", 2000)
    path = tmp_path / "logs" / "gui.log"
    handler = file_handler(path)
    logger.addHandler(handler)
    set_folder("/home/me/data [x]")
    try:
        logger.warning("several\nlines")
        logger.info("last")
    finally:
        set_folder("")
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    entries = read_back(path)
    assert [e.text for e in entries] == ["several\nlines", "last"]
    assert entries[0].level == logging.WARNING
    for i in range(200):
        logger.info("message %d", i)
    handler.close()
    assert len(list(path.parent.iterdir())) == 3 and read_back(tmp_path / "none") == []
    assert sum(f.stat().st_size for f in path.parent.iterdir()) < 7000


def test_other_threads_work_for_the_same_folder():
    set_folder("/x")
    try:
        assert set(parallel_map(lambda _: current_folder(), "abcd", 4)) == {"/x"}
        seen = []
        copy = inherit()
        t = threading.Thread(target=lambda: (seen.append(current_folder()), copy(),
                                             seen.append(current_folder())))
        t.start()
        t.join()
        assert seen == ["", "/x"]
    finally:
        set_folder("")


def test_messages_of_a_folder_have_its_name(many):
    a = many("one", "two", start=False)
    logger = logging.getLogger("dcache_sync")
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(a.store)
    try:
        for f in a.folders:
            for i in range(3):
                (f.root / f"{f.root.name}{i}.txt").write_text("x")
            f.start()
        assert idle(*a.folders)
    finally:
        logger.removeHandler(a.store)
        logger.setLevel(level)
    a.window.log.refresh()
    transfers = [e for e in a.window.log.entries if "local -> dCache" in e.text]
    assert len(transfers) == 6
    assert all(e.folder.rsplit("/", 1)[-1] in e.text for e in transfers)


# ---- the command ----

def test_second_start_adds_the_folder(tmp_path):
    """In real processes."""
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "XDG_CONFIG_HOME": str(tmp_path / "c"),
           "XDG_STATE_HOME": str(tmp_path / "s"), "USER": f"test-{os.getpid()}",
           "LOGNAME": f"test-{os.getpid()}"}
    root = tmp_path / "box"
    root.mkdir()
    Config(remote_root="/x", api="https://127.0.0.1:1/api/v1", tokenfile="/none").save(root)
    command = [sys.executable, "-m", "dcache_sync.gui.app"]
    first = subprocess.Popen(command, env=env, stderr=subprocess.PIPE, text=True)
    try:
        config = tmp_path / "c" / "dcache-sync" / "gui.conf"
        log = tmp_path / "s" / "dcache-sync" / "gui.log"
        assert wait_for(log.exists)
        second = subprocess.run([*command, str(root)], env=env, capture_output=True, text=True,
                                timeout=20)
        assert "adding" in second.stdout, second.stdout + second.stderr
        assert wait_for(lambda: log.exists() and "[" + str(root) + "]" in log.read_text())
    finally:
        first.terminate()
        _, shown = first.communicate(timeout=10)
    assert " [box] " in shown                              # also in the terminal
    assert not [line for line in shown.splitlines() if "Logging error" in line]
    assert str(root) in config.read_text()


def test_the_version_is_in_the_settings(many):
    assert __version__ in many(start=False).window.settings.program.version.text()
