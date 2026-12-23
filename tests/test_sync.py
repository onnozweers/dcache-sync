"""End-to-end sync scenarios against the in-memory dCache stand-in."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from dcache_sync.config import Config
from dcache_sync.sync import MassDeleteError, Syncer

from fake_remote import FakeRemote


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "dcache-sync"
    root.mkdir()
    cfg = Config(remote_root="/pnfs/example.org/home/alice/dcache-sync", settle_time=0)
    cfg.save(root)
    remote = FakeRemote()
    syncer = Syncer(root, cfg, remote)
    yield root, remote, syncer
    syncer.state.close()


def write(root: Path, rel: str, data: bytes, age: float = 10) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    t = time.time() - age  # older than settle_time
    os.utime(p, (t, t))


def files(root: Path) -> dict[str, bytes]:
    out = {}
    for p in root.rglob("*"):
        rel = p.relative_to(root).as_posix()
        if rel.startswith(".dcache-sync") or not p.is_file():
            continue
        out[rel] = p.read_bytes()
    return out


def sync(syncer, **kw):
    result = syncer.round(**kw)
    assert not result.report.errors, result.report.errors
    return result


def test_first_sync_merges_both_sides(env):
    root, remote, s = env
    write(root, "local.txt", b"from laptop")
    remote.write("docs/remote.txt", b"from dcache")
    sync(s)
    assert files(root) == {"local.txt": b"from laptop", "docs/remote.txt": b"from dcache"}
    assert remote.read("local.txt") == b"from laptop"
    # Second round: nothing to do.
    assert sync(s).plan.work == []


def test_identical_files_on_both_sides_are_not_transferred(env):
    root, remote, s = env
    write(root, "same.dat", b"x" * 1000)
    remote.write("same.dat", b"x" * 1000)
    sync(s)
    assert not [c for c in remote.calls if c.startswith(("put", "get"))]


def test_local_change_replaces_remote_file(env):
    root, remote, s = env
    write(root, "a.txt", b"v1")
    sync(s)
    old_id = remote.files["a.txt"]["id"]
    write(root, "a.txt", b"version 2")
    sync(s)
    assert remote.read("a.txt") == b"version 2"
    assert remote.files["a.txt"]["id"] != old_id
    assert not [p for p in remote.files if p.startswith(".dcache-sync-up-")]


def test_remote_change_is_downloaded(env):
    root, remote, s = env
    remote.write("a.txt", b"v1")
    sync(s)
    remote.delete("a.txt")
    remote.write("a.txt", b"new version from the cluster")
    sync(s)
    assert (root / "a.txt").read_bytes() == b"new version from the cluster"


def test_conflict_keeps_both_versions(env):
    root, remote, s = env
    write(root, "report.txt", b"v1")
    sync(s)
    write(root, "report.txt", b"laptop edit")
    remote.delete("report.txt")
    remote.write("report.txt", b"cluster edit")
    sync(s)
    got = files(root)
    assert got["report.txt"] == b"cluster edit"
    conflicts = [p for p in got if "(conflict " in p]
    assert len(conflicts) == 1 and got[conflicts[0]] == b"laptop edit"
    assert remote.read(conflicts[0]) == b"laptop edit"
    assert sync(s).plan.work == []


def test_deletion_propagates_and_local_deletes_go_to_trash(env):
    root, remote, s = env
    write(root, "keep.txt", b"k")
    write(root, "gone-local.txt", b"1")
    remote.write("gone-remote.txt", b"2")
    sync(s)
    (root / "gone-local.txt").unlink()
    remote.delete("gone-remote.txt")
    sync(s)
    assert "gone-local.txt" not in remote.files
    assert not (root / "gone-remote.txt").exists()
    trashed = list((root / ".dcache-sync" / "trash").rglob("gone-remote.txt"))
    assert trashed and trashed[0].read_bytes() == b"2"


def test_modification_wins_over_deletion(env):
    root, remote, s = env
    write(root, "a.txt", b"v1")
    sync(s)
    write(root, "a.txt", b"edited locally")
    remote.delete("a.txt")
    sync(s)
    assert remote.read("a.txt") == b"edited locally"


def test_local_rename_becomes_remote_move(env):
    root, remote, s = env
    write(root, "old/name.bin", b"big data" * 1000)
    sync(s)
    file_id = remote.files["old/name.bin"]["id"]
    (root / "new").mkdir()
    os.rename(root / "old" / "name.bin", root / "new" / "renamed.bin")
    remote.calls.clear()
    sync(s)
    assert remote.files["new/renamed.bin"]["id"] == file_id  # moved, not re-uploaded
    assert not [c for c in remote.calls if c.startswith("put")]
    assert "old/name.bin" not in remote.files


def test_remote_rename_becomes_local_move(env):
    root, remote, s = env
    remote.write("a/data.bin", b"payload" * 1000)
    sync(s)
    remote.mkdir("b")
    remote.move("a/data.bin", "b/data.bin")
    remote.calls.clear()
    sync(s)
    assert (root / "b" / "data.bin").exists() and not (root / "a" / "data.bin").exists()
    assert not [c for c in remote.calls if c.startswith("get")]


def test_tape_only_files_are_never_downloaded(env):
    root, remote, s = env
    remote.write("archive/run1.tar", b"on tape", online=False)
    result = sync(s)
    assert not (root / "archive" / "run1.tar").exists()
    assert any("tape" in sk.reason for sk in result.plan.skipped)


def purge_after_scan(remote, syncer, monkeypatch, rel):
    """The disk copy of a file on tape is removed just after the scan."""
    real = syncer.scan_remote

    def scan():
        snap = real()
        remote.files[rel]["online"] = False
        return snap
    monkeypatch.setattr(syncer, "scan_remote", scan)


def test_file_purged_after_the_scan_is_not_downloaded(env, monkeypatch):
    root, remote, s = env
    remote.write("archive/run1.tar", b"on disk and tape")
    purge_after_scan(remote, s, monkeypatch, "archive/run1.tar")
    result = sync(s)
    assert [a.path for a, _ in result.report.retry] == ["archive/run1.tar"]
    assert not [c for c in remote.calls if c.startswith("get")]
    # As in watch mode: the next round, without a full scan, knows about it.
    result = sync(s, full_remote_scan=False)
    assert not result.report.retry
    assert [sk.path for sk in result.plan.skipped] == ["archive/run1.tar"]


def test_conflict_with_a_file_purged_after_the_scan(env, monkeypatch):
    root, remote, s = env
    remote.write("run1.tar", b"theirs")
    write(root, "run1.tar", b"mine")
    purge_after_scan(remote, s, monkeypatch, "run1.tar")
    result = sync(s)
    assert not result.report.retry
    assert not [c for c in remote.calls if c.startswith("get")]
    [(name, data)] = files(root).items()
    assert "conflict" in name and data == b"mine"
    assert remote.read(name) == b"mine" and remote.read("run1.tar") == b"theirs"


def test_skipped_files_are_reported_once_per_reason(env, caplog):
    root, remote, s = env
    for i in range(5):
        remote.write(f"run{i}.tar", b"on tape", online=False)
    sync(s)
    [line] = [r.getMessage() for r in caplog.records]
    assert line.startswith("Skipping 5: only on tape")
    assert "'run2.tar' and 2 more" in line and "run3" not in line

    caplog.clear()
    sync(s)
    assert not caplog.records                       # nothing new

    remote.write("later.tar", b"on tape", online=False)
    sync(s)
    [line] = [r.getMessage() for r in caplog.records]
    assert line.startswith("Skipping 1:") and "'later.tar'" in line

    caplog.clear()
    remote.files["run0.tar"]["online"] = True       # staged, synced ...
    sync(s)
    (root / "run0.tar").unlink()
    sync(s)
    assert not caplog.records


def test_mass_delete_is_refused(env):
    root, remote, s = env
    for i in range(30):
        write(root, f"f{i}.txt", b"x%d" % i)
    sync(s)
    for i in range(30):
        (root / f"f{i}.txt").unlink()
    with pytest.raises(MassDeleteError):
        s.round()
    assert len(remote.files) == 30
    sync(s, allow_mass_delete=True)
    assert remote.files == {}


def test_missing_local_folder_never_deletes_remote(env):
    root, remote, s = env
    write(root, "a.txt", b"1")
    sync(s)
    import shutil
    shutil.rmtree(root)
    root.mkdir()  # e.g. an empty mount point
    with pytest.raises(RuntimeError, match="missing"):
        s.round()
    assert "a.txt" in remote.files


def test_unreadable_remote_folder_is_not_seen_as_deleted(env):
    root, remote, s = env
    remote.write("sub/a.txt", b"1")
    sync(s)
    remote.fail_list.add("sub")
    result = s.round()
    assert not result.plan.of("delete_local", "rmdir_local")
    assert (root / "sub" / "a.txt").exists()


def test_file_being_written_is_left_for_next_round(env):
    root, remote, s = env
    s.local.settle_time = 60
    write(root, "busy.log", b"growing", age=0)
    sync(s)
    assert "busy.log" not in remote.files


def test_folders_are_created_and_removed(env):
    root, remote, s = env
    (root / "empty-local").mkdir()
    remote.mkdir("empty-remote")
    sync(s)
    assert "empty-local" in remote.dirs and (root / "empty-remote").is_dir()
    (root / "empty-local").rmdir()
    (root / "empty-remote" / ".DS_Store").write_bytes(b"junk")  # ignored clutter
    remote.delete("empty-remote")
    sync(s)
    assert "empty-local" not in remote.dirs
    assert not (root / "empty-remote").exists()


def test_ignored_files_stay_local(env):
    root, remote, s = env
    write(root, ".DS_Store", b"x")
    write(root, "~$report.docx", b"lock")
    sync(s)
    assert remote.files == {}


def test_remote_with_md5_only(env, tmp_path):
    root, remote, s = env
    remote.algorithms = ("md5",)
    write(root, "same.dat", b"identical")
    remote.write("same.dat", b"identical")
    sync(s)
    assert not [c for c in remote.calls if c.startswith(("put", "get"))]


def test_partial_refresh_after_events(env):
    root, remote, s = env
    remote.write("a/1.txt", b"1")
    remote.write("b/2.txt", b"2")
    sync(s)
    remote.write("a/new.txt", b"new")
    remote.calls.clear()
    s.refresh_remote(["a"])  # what an event on folder 'a' triggers
    assert remote.calls == ["list a"]
    sync(s, full_remote_scan=False)
    assert (root / "a" / "new.txt").read_bytes() == b"new"


def test_dry_run_changes_nothing(env):
    root, remote, s = env
    write(root, "a.txt", b"1")
    remote.write("b.txt", b"2")
    result = s.round(dry_run=True)
    assert {a.kind for a in result.plan.work} == {"upload", "download"}
    assert "a.txt" not in remote.files and not (root / "b.txt").exists()


def test_remote_change_during_sync_is_not_overwritten(env):
    """Between scan and upload, someone replaces the file in dCache."""
    root, remote, s = env
    write(root, "a.txt", b"v1")
    sync(s)
    write(root, "a.txt", b"local v2")
    plan, _ = s.make_plan()
    remote.delete("a.txt")
    remote.write("a.txt", b"written on the cluster meanwhile")
    from dcache_sync.executor import Executor
    report = Executor(s.local, s.remote, s.state, s.remote_snap).run(plan)
    assert report.retry and not report.errors
    assert remote.read("a.txt") == b"written on the cluster meanwhile"
    assert not [p for p in remote.files if p.startswith(".dcache-sync-up-")]
    sync(s)  # next round sees both changes: conflict, both kept
    assert remote.read("a.txt") == b"written on the cluster meanwhile"
    assert any("(conflict " in p for p in remote.files)


def test_local_change_during_sync_is_not_overwritten(env):
    root, remote, s = env
    remote.write("a.txt", b"v1")
    sync(s)
    remote.delete("a.txt")
    remote.write("a.txt", b"remote v2")
    plan, _ = s.make_plan()
    write(root, "a.txt", b"edited locally right now", age=5)
    from dcache_sync.executor import Executor
    report = Executor(s.local, s.remote, s.state, s.remote_snap).run(plan)
    assert report.retry
    assert (root / "a.txt").read_bytes() == b"edited locally right now"


def test_state_survives_restart(env, tmp_path):
    root, remote, s = env
    write(root, "a.txt", b"1")
    remote.write("b.txt", b"2")
    sync(s)
    s.state.close()
    s2 = Syncer(root, s.config, remote)
    assert s2.round(dry_run=True).plan.work == []
    s2.state.close()
    s.state = type(s2.state)(root / ".dcache-sync" / "state.db")
