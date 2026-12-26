"""Temporary files that stay behind when dcache-sync is killed."""

from __future__ import annotations

import time

import pytest

from dcache_sync.config import Config
from dcache_sync.sync import Syncer

from fake_remote import FakeRemote

OTHERS = ".dcache-sync-up-0123456789ab-big.bin"


class Killed(BaseException):
    pass


def make(root, remote):
    root.mkdir(exist_ok=True)
    config = Config(remote_root="/x", settle_time=0, transfers=1, small_transfers=1)
    config.save(root)
    time.sleep(0.01)
    return Syncer(root, config, remote)


def temporary(remote):
    return [f for f in remote.files if ".dcache-sync-up-" in f]


def killed_during(monkeypatch, syncer, method):
    """Run a round in which nothing at all happens after ``method``."""
    remote = syncer.remote
    original = getattr(remote, method)

    def die(*args):
        original(*args)
        raise Killed
    with monkeypatch.context() as m:
        m.setattr(remote, method, die)
        m.setattr(remote, "clean_up", lambda tmp: None)
        m.setattr("pathlib.Path.unlink", lambda *a, **k: None)
        with pytest.raises(Killed):
            syncer.round()
    syncer.state.close()


@pytest.mark.parametrize("method, left", [("put", 1), ("delete", 1), ("move", 0)])
def test_upload(tmp_path, monkeypatch, method, left):
    root, remote = tmp_path / "box", FakeRemote()
    syncer = make(root, remote)
    (root / "d").mkdir()
    (root / "d" / "f").write_text("one")
    syncer.round()
    assert list(syncer.remote.uploads) == []
    (root / "d" / "f").write_text("two!")
    remote.write(OTHERS, b"another computer is uploading this")
    killed_during(monkeypatch, syncer, method)
    assert len(temporary(remote)) == left + 1

    syncer = make(root, remote)
    syncer.round(dry_run=True)
    assert len(temporary(remote)) == left + 1        # status changes nothing
    result = syncer.round()
    assert not result.report.errors
    assert temporary(remote) == [OTHERS]
    assert remote.read("d/f") == b"two!" and (root / "d" / "f").read_text() == "two!"
    assert list(syncer.remote.uploads) == []
    assert not syncer.round().plan.work


def test_kept_until_it_is_really_removed(tmp_path, monkeypatch):
    root, remote = tmp_path / "box", FakeRemote()
    syncer = make(root, remote)
    (root / "f").write_text("data")
    time.sleep(0.01)
    killed_during(monkeypatch, syncer, "put")
    syncer = make(root, remote)

    def fail(rel):
        raise RuntimeError("not now")
    with monkeypatch.context() as m:
        m.setattr(remote, "discard", fail)
        syncer.round()
    assert len(temporary(remote)) == 1
    syncer.round()
    assert not temporary(remote) and list(remote.files) == ["f"]


def test_download(tmp_path, monkeypatch):
    root, remote = tmp_path / "box", FakeRemote()
    remote.write("f", b"data")
    syncer = make(root, remote)
    killed_during(monkeypatch, syncer, "get")
    tmp = root / ".dcache-sync" / "tmp"
    (tmp / "something-else").write_text("not ours")
    assert len(list(tmp.iterdir())) == 2
    make(root, remote).round()
    assert [p.name for p in tmp.iterdir()] == ["something-else"]
    assert (root / "f").read_bytes() == b"data"
