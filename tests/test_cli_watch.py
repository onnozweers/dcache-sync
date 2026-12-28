"""The command line and watch mode, with the in-memory dCache stand-in."""

from __future__ import annotations

import os
import threading
import time

from dcache_sync import cli
from dcache_sync.config import Config
from dcache_sync.status import Limit, Space
from dcache_sync.sync import Syncer
from dcache_sync.watch import Watcher

from fake_remote import FakeRemote


def setup(tmp_path, monkeypatch):
    root = tmp_path / "box"
    root.mkdir()
    Config(remote_root="/pnfs/x/box", settle_time=0, debounce=0.2).save(root)
    remote = FakeRemote()
    monkeypatch.setattr(cli, "connect", lambda config: remote)
    return root, remote


def test_status_then_sync(tmp_path, monkeypatch, capsys):
    root, remote = setup(tmp_path, monkeypatch)
    (root / "hello.txt").write_bytes(b"hi")
    remote.write("from-dcache.txt", b"yo")
    time.sleep(0.01)
    assert cli.main(["status", str(root)]) == 0
    out = capsys.readouterr().out
    assert "local -> dCache" in out and "dCache -> local" in out
    assert remote.files.keys() == {"from-dcache.txt"}  # status changed nothing
    assert cli.main(["sync", str(root / ".")]) == 0
    assert "2 change(s) synced" in capsys.readouterr().out
    assert cli.main(["status", str(root)]) == 0
    assert "Everything is in sync." in capsys.readouterr().out


def test_status_shows_the_space(tmp_path, monkeypatch, capsys):
    root, remote = setup(tmp_path, monkeypatch)
    answers = [Space((Limit("group", 5 * 10**9, 10**12), Limit("poolgroup", 10**13, 10**14))),
               Space((Limit("poolgroup", 0, 10**14),))]
    remote.space = lambda: answers.pop(0)
    for text in ("In dCache: about 5.0 GB available (group quota).",
                 "In dCache: no space available (poolgroup)."):
        assert cli.main(["status", str(root)]) == 0
        assert text in capsys.readouterr().out
    assert cli.main(["status", str(root)]) == 0          # it can't be asked now
    assert "available" not in capsys.readouterr().out


def test_skipped_files_are_listed_once(tmp_path, monkeypatch, capsys, caplog):
    root, remote = setup(tmp_path, monkeypatch)
    for i in range(5):
        remote.write(f"run{i}.tar", b"on tape", online=False)
    assert cli.main(["status", str(root)]) == 0
    assert capsys.readouterr().out.count("run4.tar") == 1
    assert not caplog.records                       # not logged as well
    assert cli.main(["sync", str(root)]) == 0
    out = capsys.readouterr().out
    assert "5 skipped" in out and "run4.tar" not in out
    assert cli.main(["-v", "sync", str(root)]) == 0
    assert capsys.readouterr().out.count("run4.tar") == 1


def test_files_that_changed_just_now(tmp_path, monkeypatch, capsys):
    root, remote = setup(tmp_path, monkeypatch)
    config = Config.load(root)
    config.settle_time = 1000
    config.save(root)
    old = time.time() - 5000
    (root / "old.txt").write_text("old")
    os.utime(root / "old.txt", (old, old))
    for name in ("new1.txt", "new2.txt"):
        (root / name).write_text("new")
    for command in ("status", "sync"):
        assert cli.main([command, str(root)]) == 0
        assert "2 file(s) changed just now" in capsys.readouterr().out
    assert list(remote.files) == ["old.txt"]
    os.utime(root / "new1.txt", (old, old))
    (root / "new2.txt").unlink()
    assert cli.main(["sync", str(root)]) == 0
    assert "just now" not in capsys.readouterr().out
    # A new time, but no change: that's nothing to tell.
    assert cli.main(["status", str(root)]) == 0
    assert "Everything is in sync." in capsys.readouterr().out


def test_file_from_the_future_is_synced(tmp_path, monkeypatch):
    """The clock was wrong when it was written."""
    root, remote = setup(tmp_path, monkeypatch)
    config = Config.load(root)
    config.settle_time = 2
    config.save(root)
    (root / "a.txt").write_text("a")
    later = time.time() + 7200
    os.utime(root / "a.txt", (later, later))
    assert cli.main(["sync", str(root)]) == 0
    assert list(remote.files) == ["a.txt"]


def test_watch_syncs_a_file_written_just_before_it_started(tmp_path):
    root = tmp_path / "box"
    root.mkdir()
    config = Config(remote_root="/x", settle_time=0.5, debounce=0.1)
    config.save(root)
    remote = FakeRemote()
    (root / "a.txt").write_text("a")
    watcher = Watcher(Syncer(root, config, remote))
    thread = threading.Thread(target=watcher.run)
    thread.start()
    try:
        end = time.time() + 5
        while not remote.files and time.time() < end:
            time.sleep(0.02)
    finally:
        watcher.stop()
        thread.join(5)
    assert list(remote.files) == ["a.txt"]


def test_sync_from_subfolder_finds_root(tmp_path, monkeypatch, capsys):
    root, remote = setup(tmp_path, monkeypatch)
    (root / "deep" / "er").mkdir(parents=True)
    assert cli.main(["sync", str(root / "deep" / "er")]) == 0
    assert "deep/er" in remote.dirs


def test_watch_picks_up_local_and_remote_changes(tmp_path):
    root = tmp_path / "box"
    root.mkdir()
    cfg = Config(remote_root="/pnfs/x/box", settle_time=0, debounce=0.2, poll_interval=1)
    cfg.save(root)
    remote = FakeRemote()
    watcher = Watcher(Syncer(root, cfg, remote))
    t = threading.Thread(target=watcher.run, daemon=True)
    t.start()
    try:
        time.sleep(0.5)
        (root / "new.txt").write_bytes(b"written while watching")
        remote.write("remote.txt", b"from the cluster")
        deadline = time.time() + 10
        while time.time() < deadline:
            if "new.txt" in remote.files and (root / "remote.txt").exists():
                break
            time.sleep(0.1)
        assert remote.read("new.txt") == b"written while watching"
        assert (root / "remote.txt").read_bytes() == b"from the cluster"
    finally:
        watcher.stop()
        t.join(5)
    assert not t.is_alive()
