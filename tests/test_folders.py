"""Making and deleting many folders and files in dCache at the same time."""

from __future__ import annotations

import logging
import os
import shutil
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


class Deleting(Remote):
    """Counts how many deletions run at the same time."""

    def __init__(self, concurrency=8):
        super().__init__(concurrency)
        self.deleting = self.most_deleting = 0
        self.on_delete = lambda rel: None

    def delete(self, rel, is_dir=False):
        with self.lock:
            self.deleting += 1
            self.most_deleting = max(self.most_deleting, self.deleting)
        try:
            time.sleep(0.003)
            self.on_delete(rel)
            with self.lock:
                super().delete(rel, is_dir)      # fails if a folder isn't empty
        finally:
            with self.lock:
                self.deleting -= 1


def synced_then_removed(tmp_path, remote):
    """A tree that is in dCache, and no longer here."""
    syncer = make(tmp_path, remote)
    for i in range(30):
        (syncer.root / "a1" / f"{i}.txt").write_text(f"{i}")
    time.sleep(0.01)
    assert not syncer.round().report.errors and len(remote.files) == 31
    for folder in syncer.root.glob("a*"):
        shutil.rmtree(folder)
    return syncer


@pytest.mark.parametrize("concurrency", [1, 8])
def test_everything_is_deleted(tmp_path, concurrency, caplog):
    remote = Deleting(concurrency)
    syncer = synced_then_removed(tmp_path, remote)
    caplog.clear()
    with caplog.at_level(logging.INFO, "dcache_sync.progress"):
        result = syncer.round(allow_mass_delete=True)
    assert not result.report.errors and not result.report.retry
    assert not remote.files and remote.dirs == {""}
    assert remote.most_deleting == concurrency
    lines = [r.getMessage() for r in caplog.records if r.name == "dcache_sync.progress"]
    assert lines == ["Deleting 31 files in dCache.", "Removing 64 folders in dCache."]
    assert not syncer.round().plan.work


def test_a_file_replaced_in_dcache_is_not_deleted(tmp_path):
    """Also not if that happens while other files are being deleted."""
    remote = Deleting()
    syncer = synced_then_removed(tmp_path, remote)
    done = []

    def replace(rel):
        with remote.lock:
            if not done:
                done.append(rel)
                del remote.files["a1/9.txt"]
                remote.write("a1/9.txt", b"new version")
    # Sorted by name, so this is among the last ones.
    remote.on_delete = replace
    result = syncer.round(allow_mass_delete=True)
    assert set(remote.files) == {"a1/9.txt"} and remote.read("a1/9.txt") == b"new version"
    assert {"a1/9.txt", "a1"} <= {a.path for a, _ in result.report.retry}
    syncer.round()
    assert (syncer.root / "a1" / "9.txt").read_text() == "new version"


def test_one_file_can_not_be_deleted(tmp_path):
    remote = Deleting()
    syncer = synced_then_removed(tmp_path, remote)

    def refuse(rel):
        if rel == "a1/5.txt":
            raise PermissionError("no")
    remote.on_delete = refuse
    result = syncer.round(allow_mass_delete=True)
    assert set(remote.files) == {"a1/5.txt"} and remote.dirs == {"", "a1"}
    assert [a.path for a, _ in result.report.errors] == ["a1/5.txt"]


def test_dcache_goes_away_while_deleting(tmp_path):
    remote = Deleting()
    syncer = synced_then_removed(tmp_path, remote)

    def gone(*args):
        raise httpx.ConnectError("no route to host")

    def error(rel):
        if len(remote.files) <= 20:
            remote.stat = gone
            gone()
    remote.on_delete = error
    with pytest.raises(ServerUnavailable):
        syncer.round(allow_mass_delete=True)
    assert 10 < len(remote.files) <= 20
    del remote.stat
    remote.on_delete = lambda rel: None
    syncer.round(allow_mass_delete=True)
    assert not remote.files and remote.dirs == {""}
    assert not syncer.round().plan.work


# ---- our view of dCache ----

def tree(tmp_path, remote):
    root, old = tmp_path / "tree", time.time() - 100
    for i in range(12):
        path = root / f"t/a{i % 4}/b{i}/f.txt"
        path.parent.mkdir(parents=True)
        path.write_text(str(i))
        os.utime(path, (old, old))
    return root, Syncer(root, Config(remote_root="/x"), remote)


@pytest.mark.parametrize("order", [sorted, lambda dirs: sorted(dirs, reverse=True)])
def test_new_folders_are_known_after_the_round(tmp_path, monkeypatch, order):
    """In any order: otherwise files there seem to be deleted in dCache, and
    the next round deletes them here."""
    remote = FakeRemote()
    refresh = remote.refresh
    monkeypatch.setattr(remote, "refresh", lambda snap, dirs, **k: refresh(snap, order(dirs), **k))
    root, syncer = tree(tmp_path, remote)
    syncer.round()
    assert set(syncer.remote_snap.entries) == set(remote.scan().entries)
    assert not syncer.round(full_remote_scan=False).plan.work
    assert len(list(root.glob("t/*/*/f.txt"))) == 12


def test_listing_part_of_new_folders():
    remote = FakeRemote()
    snap = remote.scan()
    remote.write("a/b/c/f.txt", b"x")
    remote.refresh(snap, ["a/b/c", "a/b", ""])              # not "a"
    assert set(snap.entries) == set(remote.scan().entries)


def test_ask_dcache_before_deleting_a_local_file(tmp_path):
    remote = FakeRemote()
    root, syncer = tree(tmp_path, remote)
    syncer.round()
    for path in ("t/a0/b0/f.txt", "t/a1/b1/f.txt"):
        del syncer.remote_snap.entries[path]                # we think that they are gone
    remote.delete("t/a1/b1/f.txt")                          # and this one is
    syncer.round(full_remote_scan=False)
    assert (root / "t/a0/b0/f.txt").exists() and not (root / "t/a1/b1/f.txt").exists()
    assert not syncer.round().report.errors
    assert (root / "t/a0/b0/f.txt").exists()
