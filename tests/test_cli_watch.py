"""The command line and watch mode, with the in-memory dCache stand-in."""

from __future__ import annotations

import threading
import time

from dcache_sync import cli
from dcache_sync.config import Config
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
