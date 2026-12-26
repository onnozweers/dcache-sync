"""Uploading and downloading several files at the same time."""

from __future__ import annotations

import threading
import time
from collections import Counter

import pytest

import dcache_sync.executor as executor
from dcache_sync.config import Config
from dcache_sync.sync import Syncer

from fake_remote import FakeRemote


class SlowRemote(FakeRemote):
    """Remembers how many transfers ran at the same time."""

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.running = self.most = 0
        self.aborted = threading.Event()
        self.on_put = lambda rel: time.sleep(0.01)

    def _slow(self, func, *args):
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
        try:
            time.sleep(0.01)
            return func(*args)
        finally:
            with self.lock:
                self.running -= 1

    def put(self, local_path, rel):
        self.on_put(rel)
        self._slow(super().put, local_path, rel)

    def get(self, rel, local_path):
        self._slow(super().get, rel, local_path)

    def abort_transfers(self):
        self.aborted.set()


def make(tmp_path, name, remote, transfers, small=None):
    root = tmp_path / name
    root.mkdir()
    cfg = Config(remote_root="/x", settle_time=0, transfers=transfers,
                 small_transfers=small or transfers)
    cfg.save(root)
    return root, Syncer(root, cfg, remote)


def fill(root, n=30):
    for i in range(n):
        p = root / f"d{i % 3}" / "e" / f"{i}.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"file {i}")
    time.sleep(0.01)


@pytest.mark.parametrize("transfers, small, most_large, most_small", [
    (2, 6, 2, 6), (6, 2, 6, 2), (1, 1, 1, 1)])
def test_large_and_small_files(tmp_path, monkeypatch, transfers, small, most_large, most_small):
    """Each has its own limit, and the highest is the limit for all."""
    monkeypatch.setattr(executor, "SMALL", 100)
    remote = SlowRemote()
    lock, running, seen = threading.Lock(), Counter(), []

    def transfer(func, large, *args):
        with lock:
            running[large] += 1
            seen.append((running[True], running[False]))
        try:
            time.sleep(0.03 if large else 0.005)
            func(*args)
        finally:
            with lock:
                running[large] -= 1
    put, get = FakeRemote.put, FakeRemote.get
    remote.put = lambda path, rel: transfer(put, "large" in rel, remote, path, rel)
    remote.get = lambda rel, path: transfer(get, "large" in rel, remote, rel, path)
    a, sa = make(tmp_path, "a", remote, transfers, small)
    b, sb = make(tmp_path, "b", remote, transfers, small)
    for i in range(12):
        (a / f"large{i}").write_text("x" * 101)
    for i in range(200):                     # so these take longer than the large ones
        (a / f"small{i}").write_text("x" * 100)
    time.sleep(0.01)
    for syncer in (sa, sb):
        seen.clear()
        assert not syncer.round().report.errors
        assert max(n for n, _ in seen) == most_large and max(n for _, n in seen) == most_small
        assert max(n + m for n, m in seen) == max(transfers, small)
    assert len(remote.files) == 212 == len([p for p in b.iterdir() if p.is_file()])


@pytest.mark.parametrize("transfers", [1, 4])
def test_transfers_are_parallel_but_bounded(tmp_path, transfers):
    remote = SlowRemote()
    a, sa = make(tmp_path, "a", remote, transfers)
    b, sb = make(tmp_path, "b", remote, transfers)
    fill(a)
    result = sa.round()
    assert not result.report.errors and remote.most == transfers
    assert len(remote.files) == 30 and not [f for f in remote.files if ".dcache-sync" in f]
    remote.most = 0
    result = sb.round()
    assert not result.report.errors and remote.most == transfers
    for i in range(30):
        assert (b / f"d{i % 3}" / "e" / f"{i}.txt").read_text() == f"file {i}"
    for s in (sa, sb):
        assert s.state.count() == 30         # every result was saved
        assert not s.round().plan.work


def test_one_failed_upload_does_not_stop_the_others(tmp_path, monkeypatch):
    monkeypatch.setattr(executor, "RETRY_DELAYS", (0.01, 0.01))
    remote = SlowRemote()
    a, s = make(tmp_path, "a", remote, 4)
    fill(a)

    def fail(rel):
        if rel.endswith("-7.txt"):
            raise ConnectionError("simulated")
    remote.on_put = fail
    result = s.round()
    assert [x.path for x, _ in result.report.errors] == ["d1/e/7.txt"]
    assert len(remote.files) == 29
    remote.on_put = lambda rel: None
    assert [x.path for x in s.round().report.done if x.kind == "upload"] == ["d1/e/7.txt"]


def test_rejected_credentials_stop_the_round(tmp_path):
    from ada.exceptions import AdaAuthenticationError

    remote = SlowRemote()
    a, s = make(tmp_path, "a", remote, 4)
    fill(a)
    started = []

    def reject(rel):
        started.append(rel)
        raise AdaAuthenticationError("expired")
    remote.on_put = reject
    with pytest.raises(AdaAuthenticationError):
        s.round()
    assert len(started) < 30 and not remote.files


def test_ctrl_c_breaks_off_transfers_and_cleans_up(tmp_path, monkeypatch):
    remote = SlowRemote()
    a, s = make(tmp_path, "a", remote, 2)
    fill(a)
    for i in range(3):
        remote.mkdir(f"d{i}/e")              # that isn't what is interrupted here
    busy = threading.Barrier(3)

    def endless(rel):
        busy.wait(5)
        assert remote.aborted.wait(5), "not broken off"
        raise ConnectionError("connection closed")
    remote.on_put = endless

    def interrupted(futures):
        busy.wait(5)                         # both transfers are running
        raise KeyboardInterrupt
    monkeypatch.setattr(executor, "as_completed", interrupted)
    with pytest.raises(KeyboardInterrupt):
        s.round()
    assert not remote.files and remote.running == 0
    monkeypatch.undo()
    remote.on_put = lambda rel: None
    s.round()                                # and the next round continues
    assert len(remote.files) == 30
