"""Files that are still being written are not read."""

from __future__ import annotations

import os
import time

import pytest

from dcache_sync import checksum
from dcache_sync.config import Config
from dcache_sync.localfs import LocalFS
from dcache_sync.sync import Syncer

from fake_remote import FakeRemote


@pytest.fixture
def box(tmp_path, monkeypatch):
    (tmp_path / "box").mkdir()
    config = Config(remote_root="/x", settle_time=60)
    config.save(tmp_path / "box")
    syncer = Syncer(tmp_path / "box", config, FakeRemote())
    syncer.reads, real = [], checksum.compute

    def compute(path, *args, **kwargs):
        syncer.reads.append(os.path.basename(path))
        return real(path, *args, **kwargs)
    monkeypatch.setattr(checksum, "compute", compute)
    yield syncer
    syncer.close()


def age(path, seconds=100.0):
    then = time.time() - seconds
    os.utime(path, (then, then))


def test_a_recent_file_is_not_read(box):
    file = box.root / "film.iso"
    file.write_bytes(b"part")
    result = box.round()
    assert result.plan.recent == ["film.iso"] and not box.reads and not box.remote.files
    age(file)
    assert not box.round().plan.recent
    assert "film.iso" in box.reads and box.remote.files["film.iso"]["data"] == b"part"


def test_a_recent_change_of_a_synced_file(box):
    """Not read, and above all not taken for a deleted file."""
    file = box.root / "f"
    file.write_bytes(b"old")
    age(file)
    box.round()
    file.write_bytes(b"new")
    box.reads.clear()
    result = box.round()
    assert result.plan.recent == ["f"] and not result.plan.work and not box.reads
    age(file, 90)
    box.round()
    assert box.remote.files["f"]["data"] == b"new"


@pytest.mark.parametrize("size", [10, 5_000_000])
def test_a_file_that_goes_on_growing_while_it_is_read(box, monkeypatch, size):
    monkeypatch.setattr(LocalFS, "LOOK", 0)
    file = box.root / "f"
    file.write_bytes(b"x" * size)
    age(file)
    pieces, real = [], checksum.compute

    def compute(path, *args, on_bytes=None, **kwargs):
        def grow(n):
            pieces.append(n)
            if len(pieces) == 1:
                with open(path, "ab") as handle:
                    handle.write(b"more")
            on_bytes(n)
        return real(path, *args, on_bytes=grow, **kwargs)
    monkeypatch.setattr(checksum, "compute", compute)
    result = box.round()
    assert result.plan.recent == ["f"] and not result.plan.work and len(pieces) == 1
    monkeypatch.setattr(checksum, "compute", real)
    age(file)
    box.round()
    assert len(box.remote.files["f"]["data"]) == size + 4


def test_written_during_a_long_scan(box, monkeypatch):
    """The scan began long before the file was written."""
    file = box.root / "f"
    file.write_bytes(b"x")
    later = time.time() + 600
    os.utime(file, (later, later))
    monkeypatch.setattr("dcache_sync.localfs.time.time", lambda: later + 1)
    assert box.round().plan.recent == ["f"] and not box.reads
