"""Making many folders in dCache at the same time."""

from __future__ import annotations

import threading
import time

import httpx
import pytest
from ada.exceptions import AdaAPIError

import dcache_sync.executor as executor
from dcache_sync.config import Config
from dcache_sync.errors import ServerUnavailable
from dcache_sync.models import parent_of
from dcache_sync.sync import Syncer

from fake_remote import FakeRemote


class Remote(FakeRemote):
    def __init__(self, concurrency=8):
        super().__init__()
        self.concurrency = concurrency
        self.lock = threading.Lock()
        self.running = self.most = 0
        self.made = []
        self.error = lambda rel: None

    def mkdir(self, rel):
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
        try:
            time.sleep(0.003)
            error = self.error(rel)
            if error:
                raise error
            assert parent_of(rel) in self.dirs, f"{rel} before the folder it's in"
            with self.lock:
                self.made.append(rel)
                super().mkdir(rel)
        finally:
            with self.lock:
                self.running -= 1


def make(tmp_path, remote):
    root = tmp_path / "box"
    root.mkdir()
    config = Config(remote_root="/x", settle_time=0)
    config.save(root)
    for a in range(4):
        for b in range(5):
            (root / f"a{a}" / f"b{b}" / "c" / "d").mkdir(parents=True)
    (root / "a1" / "b1" / "c" / "f.txt").write_text("data")
    time.sleep(0.01)
    return Syncer(root, config, remote)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(executor, "RETRY_DELAYS", (0.01, 0.01))


@pytest.mark.parametrize("concurrency", [1, 8])
def test_folders_are_made_level_by_level(tmp_path, concurrency):
    remote = Remote(concurrency)
    syncer = make(tmp_path, remote)
    result = syncer.round()
    assert not result.report.errors and remote.most == concurrency
    assert len(remote.made) == len(set(remote.made)) == 64      # 4 + 20 + 20 + 20
    assert "a1/b1/c/f.txt" in remote.files
    assert not syncer.round().plan.work


def test_a_folder_that_fails_at_first(tmp_path):
    remote, failed = Remote(), []

    def error(rel):
        if rel == "a2" and len(failed) < 3:
            failed.append(rel)
            return AdaAPIError("not now", 500)
    remote.error = error
    syncer = make(tmp_path, remote)
    result = syncer.round()
    assert failed and not result.report.errors
    assert len(remote.made) == len(set(remote.made)) == 64
    assert not syncer.round().plan.work


def test_one_folder_is_not_allowed(tmp_path):
    """Everything outside that folder is still synced."""
    remote = Remote()
    remote.error = lambda rel: PermissionError("no") if rel == "a2" else None
    syncer = make(tmp_path, remote)
    result = syncer.round()
    assert len(remote.made) == 48 and "a1/b1/c/f.txt" in remote.files
    assert {a.path.split("/")[0] for a, _ in result.report.errors} == {"a2"}


def test_dcache_goes_away(tmp_path):
    remote = Remote()

    def gone(*args):
        raise httpx.ConnectError("no route to host")

    def error(rel):
        if len(remote.made) >= 10:
            remote.stat = gone
            gone()
    remote.error = error
    syncer = make(tmp_path, remote)
    with pytest.raises(ServerUnavailable):
        syncer.round()
    assert len(remote.made) < 20
    del remote.stat
    remote.error = lambda rel: None
    syncer.round()
    assert len(remote.made) == len(set(remote.made)) == 64
