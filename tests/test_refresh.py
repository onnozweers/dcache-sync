"""Listing the remote folders in parallel."""

from __future__ import annotations

import threading
import time

import pytest

from dcache_sync.remote import parallel_map

from fake_remote import FakeRemote


def tree(remote):
    for i in range(6):
        for j in range(3):
            remote.write(f"d{i}/e{j}/f.txt", f"{i}{j}".encode())


class SlowRemote(FakeRemote):
    """Remembers how many listings ran at the same time."""

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.running = self.most = 0

    def list_dir(self, rel):
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
        try:
            time.sleep(0.01)
            return super().list_dir(rel)
        finally:
            with self.lock:
                self.running -= 1


def test_scan_is_parallel_but_bounded_and_gives_the_same_result():
    results = []
    for workers in (1, 4):
        remote = SlowRemote()
        remote.concurrency = workers
        tree(remote)
        snap = remote.scan()
        assert remote.most == workers
        assert len(remote.calls) == len(set(remote.calls)) == 1 + 6 + 18
        results.append(set(snap.entries))
    assert results[0] == results[1] and len(results[0]) == 6 + 18 + 18


def test_a_folder_that_fails_does_not_affect_the_others():
    remote = FakeRemote()
    tree(remote)
    before = remote.scan()
    remote.fail_list = {"d2"}
    remote.refresh(before, ["d1", "d2", "d3"])
    assert before.failed == {"d2"}
    assert "d2/e0/f.txt" in before.entries       # never read as "deleted"


@pytest.mark.parametrize("order", [["", "d1"], ["d1", ""]])
def test_folder_removed_while_it_is_being_listed(order):
    """The parent's listing says the folder is gone; the folder's own
    listing, made a moment earlier, still had contents."""
    remote = FakeRemote()
    tree(remote)
    snap = remote.scan()
    stale = remote.list_dir("d1")
    remote.dirs = {d for d in remote.dirs if not d.startswith("d1")}
    remote.files = {f: v for f, v in remote.files.items() if not f.startswith("d1/")}
    real = remote.list_dir
    remote.list_dir = lambda rel: stale if rel == "d1" else real(rel)
    remote.refresh(snap, order)
    assert not [p for p in snap.entries if p.startswith("d1")]
    assert "d3/e0/f.txt" in snap.entries


def test_parallel_map_keeps_order_and_raises():
    assert parallel_map(lambda s: s * 2, list("abcdef"), 3) == [c * 2 for c in "abcdef"]
    with pytest.raises(ZeroDivisionError):
        parallel_map(lambda s: 1 / 0, list("abc"), 2)
