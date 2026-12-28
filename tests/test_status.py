"""What a user interface needs: status, progress, pausing, stopping, and the
question about many deletions."""

from __future__ import annotations

import queue
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from ada.exceptions import AdaAPIError, AdaAuthenticationError

from dcache_sync import outage
from dcache_sync.config import Config
from dcache_sync.errors import Stopped, StorageFull
from dcache_sync.progress import Progress
from dcache_sync.remote import AdaRemote
from dcache_sync.status import Limit, Phase, Space, Trash
from dcache_sync.sync import Syncer
from dcache_sync.watch import READY, LocalEvents, Watcher

from fake_remote import FakeRemote


class Remote(FakeRemote):
    """Can be told to fail, or to hang in transfers until they're aborted."""

    def __init__(self):
        super().__init__()
        self.error = None
        self.hang = False
        self.hanging = 0
        self.aborted = threading.Event()
        self.finish = threading.Event()      # ends the hanging normally

    def stat(self, rel):
        if self.error:
            raise self.error
        return super().stat(rel)

    def _transfer(self):
        if self.hang:
            self.hanging += 1
            assert wait_for(lambda: self.aborted.is_set() or self.finish.is_set()), \
                "not broken off"
        if self.aborted.is_set():
            raise ConnectionError("connection closed")

    def put(self, local_path, rel):
        super().put(local_path, rel)
        self._transfer()

    def get(self, rel, local_path):
        super().get(rel, local_path)
        self._transfer()

    def abort_transfers(self):
        self.aborted.set()

    def allow_transfers(self):
        self.aborted.clear()


def wait_for(condition, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


class Running:
    def __init__(self, tmp_path, remote, files=0, **options):
        self.root, self.remote = tmp_path / "box", remote
        self.root.mkdir(exist_ok=True)
        options = {"settle_time": 0, "debounce": 0.05,
                   "small_transfers": options.get("transfers", 4), **options}
        config = Config(remote_root="/x", **options)
        config.save(self.root)
        for i in range(files):
            self.path(i).write_text(f"file {i}")
        time.sleep(0.01)
        self.syncer = Syncer(self.root, config, remote)
        self.watcher = Watcher(self.syncer)
        self.watcher.outage._delay = 0.1
        self.seen = []
        self.watcher.on_status = lambda status: self.seen.append(status)
        self.thread = threading.Thread(target=self.watcher.run, daemon=True)

    def path(self, i):
        return self.root / f"{i}.txt"

    def start(self):
        self.thread.start()
        return self

    @property
    def phase(self):
        return self.watcher.status.phase

    def reaches(self, phase):
        return wait_for(lambda: self.phase is phase)

    def stop(self):
        self.watcher.stop()
        self.thread.join(5)
        assert not self.thread.is_alive()
        self.syncer.close()


@pytest.fixture
def watching(tmp_path, monkeypatch):
    monkeypatch.setattr(outage, "FIRST_DELAY", 0.1)
    monkeypatch.setattr(outage, "SLICE", 0.05)
    running = []

    def make(remote, **kwargs):
        running.append(Running(tmp_path, remote, **kwargs))
        return running[-1]
    yield make
    for r in running:
        if r.thread.is_alive():
            r.stop()


# ---- status ----

def test_normal_phases(watching):
    w = watching(Remote(), files=3).start()
    assert w.reaches(Phase.IDLE)
    w.stop()
    phases = [s.phase for s in w.seen]
    assert phases[:3] == [Phase.SCANNING, Phase.SYNCING, Phase.IDLE]
    assert phases[-1] is Phase.STOPPED


@pytest.mark.parametrize("error, phase", [
    (httpx.ConnectError("no route to host"), Phase.OFFLINE),
    (AdaAPIError("maintenance", 503), Phase.OFFLINE),
    (AdaAuthenticationError("expired"), Phase.AUTH),
    (AdaAPIError("Quota exceeded", 507), Phase.FULL),
    (RuntimeError("something else"), Phase.ERROR),
])
def test_problems(watching, monkeypatch, error, phase):
    monkeypatch.setattr(Watcher, "AUTH_DELAY", 0.1)
    monkeypatch.setattr(Watcher, "FULL_DELAY", 0.1)
    remote = Remote()
    remote.error = error
    w = watching(remote, files=1, poll_interval=0.3).start()
    assert w.reaches(phase)
    assert str(error) in w.watcher.status.message
    time.sleep(0.3)
    if phase is not Phase.ERROR:
        assert [s.phase for s in w.seen].count(phase) == 1     # told once
    remote.error = None
    assert w.reaches(Phase.IDLE) and list(remote.files) == ["0.txt"]


def test_skipped_files_are_counted(watching):
    remote = Remote()
    remote.write("on-tape", b"x", online=False)
    w = watching(remote).start()
    assert w.reaches(Phase.IDLE)
    assert (w.watcher.status.errors, w.watcher.status.skipped) == (0, 1)


# ---- progress ----

def test_progress_in_numbers():
    now = [0.0]
    progress = Progress("Uploaded", 0, 4, 400, clock=lambda: now[0], kind="upload")
    progress._cost.value = 0                 # count only bytes
    assert progress.info().seconds_left is None
    progress.begin(100)
    now[0] = 2
    progress.add(50)
    info = progress.info()
    assert (info.kind, info.files, info.size, info.total_size) == ("upload", 0, 50, 400)
    assert info.speed == 25 and info.seconds_left == 14
    progress.end()
    for now[0] in range(3, 100):             # nothing happens any more
        info = progress.info()
    assert info.files == 1 and info.speed == 0 and info.seconds_left is None


def test_progress_while_making_folders(watching):
    remote, seen = Remote(), []
    remote.concurrency = 1                   # so that the numbers are certain
    w = watching(remote)
    mkdir = remote.mkdir

    def watched(rel):
        seen.append(w.watcher.progress)
        if rel == "d2" and len(seen) < 4:
            raise AdaAPIError("not now", 500)        # it is tried again
        mkdir(rel)
    remote.mkdir = watched
    w.watcher.syncer.retry_delays = (0.01,)
    for i in range(4):
        (w.root / f"d{i}").mkdir()
    w.start()
    assert w.reaches(Phase.IDLE) and len(remote.dirs) == 5
    assert [(p.kind, p.files, p.total_files) for p in seen[:2]] == [
        ("mkdir_remote", 0, 4), ("mkdir_remote", 1, 4)]
    assert not seen[0].transferring and w.watcher.progress is None


def test_time_to_finish_the_running_transfers():
    now = [0.0]
    progress = Progress("Uploaded", 0, 10, 10_000, clock=lambda: now[0], kind="upload")
    progress._cost.value = 0                 # count only bytes
    assert (progress.info().busy_files, progress.info().busy_seconds_left) == (0, 0)
    progress.begin(1000)
    assert progress.info().busy_seconds_left is None     # speed not known yet
    other = threading.Thread(target=lambda: (progress.begin(600), progress.add(100)))
    other.start()
    other.join()
    progress.add(300)
    now[0] = 4
    info = progress.info()
    assert info.busy_files == 2 and info.speed == 100
    assert info.busy_seconds_left == 12      # 700 + 500 bytes, not all 10 files
    assert info.seconds_left == 96


def test_progress_while_transferring(watching):
    remote = Remote()
    remote.hang = True
    w = watching(remote, files=3, transfers=2)
    assert w.watcher.progress is None
    w.start()
    assert wait_for(lambda: remote.hanging == 2)
    info = w.watcher.progress
    assert info.kind == "upload" and info.total_files == 3 and info.files == 0


# ---- stopping and pausing ----

@pytest.mark.parametrize("transfers", [1, 3])
@pytest.mark.parametrize("direction", ["up", "down"])
def test_stop_during_a_transfer(watching, transfers, direction):
    remote = Remote()
    remote.hang = True
    if direction == "down":
        for i in range(6):
            remote.write(f"r{i}", b"data")
    w = watching(remote, files=6 if direction == "up" else 0, transfers=transfers).start()
    assert wait_for(lambda: remote.hanging == transfers)
    start = time.monotonic()
    w.stop()
    assert time.monotonic() - start < 2
    assert remote.hanging == transfers       # no new ones were started
    assert not [f for f in remote.files if ".dcache-sync" in f]
    assert not list((w.root / ".dcache-sync").glob("tmp/*"))
    assert w.phase is Phase.STOPPED


def test_pause_and_resume(watching):
    remote = Remote()
    remote.hang = True
    w = watching(remote, files=5).start()
    assert wait_for(lambda: remote.hanging == 4)
    w.watcher.pause()
    assert w.reaches(Phase.PAUSED) and not remote.files
    remote.hang = False
    (w.root / "new.txt").write_text("made while paused")
    time.sleep(0.3)
    assert not remote.files and w.phase is Phase.PAUSED
    w.watcher.resume()
    assert w.reaches(Phase.IDLE) and len(remote.files) == 6


@pytest.mark.parametrize("error", [None, httpx.ConnectError("gone")])
def test_pause_while_waiting(watching, monkeypatch, error):
    """When idle, or when dCache is not available."""
    monkeypatch.setattr(outage, "FIRST_DELAY", 60)
    remote = Remote()
    remote.error = error
    w = watching(remote, files=1)
    w.watcher.outage._delay = 60
    w.start()
    assert w.reaches(Phase.OFFLINE if error else Phase.IDLE)
    w.watcher.pause()
    assert wait_for(lambda: w.phase is Phase.PAUSED, 2)
    remote.error = None
    w.watcher.resume()
    assert wait_for(lambda: w.phase is Phase.IDLE, 2) and len(remote.files) == 1
    w.watcher.pause()
    assert w.reaches(Phase.PAUSED)
    w.stop()                                 # also possible when paused


def test_a_pause_is_not_called_sleep(watching, monkeypatch, caplog):
    w = watching(Remote(), files=1).start()
    assert w.reaches(Phase.IDLE)
    w.watcher.pause()
    assert w.reaches(Phase.PAUSED)
    later = time.time() + 3600
    monkeypatch.setattr("dcache_sync.watch.time.time", lambda: later)
    w.seen.clear()
    with caplog.at_level("INFO"):
        w.watcher.resume()
        assert wait_for(lambda: w.seen and w.phase is Phase.IDLE)
    assert "slept" not in caplog.text


def test_pausing_at_any_moment(watching):
    """Whatever it is doing, it pauses, and nothing gets lost."""
    remote = Remote()
    w = watching(remote, files=60, transfers=3, debounce=0).start()
    for i in range(40):
        time.sleep(0.0007 * i)
        w.watcher.pause()
        if i % 3:
            assert wait_for(lambda: w.phase is Phase.PAUSED, 3)
        (w.root / f"extra{i}").write_text("x")
        w.watcher.resume()
    assert wait_for(lambda: len(remote.files) == 100 and w.phase is Phase.IDLE)
    assert not list(remote.uploads)


def test_scanning_is_broken_off(tmp_path, monkeypatch):
    w = Running(tmp_path, Remote(), files=3)
    reading = []

    def begin(self, size, original=Progress.begin):
        original(self, size)
        reading.append(w.syncer.progress.kind)
        w.syncer.cancel()
    with monkeypatch.context() as m:
        m.setattr(Progress, "begin", begin)
        with pytest.raises(Stopped):
            w.syncer.round()
    assert reading == ["read"] and not w.remote.files
    w.syncer.cancelled.clear()
    w.syncer.remote_snap = None
    w.syncer.round()
    assert len(w.remote.files) == 3
    w.syncer.cancelled.set()
    with pytest.raises(Stopped):
        w.remote.scan()
    w.syncer.close()


def test_connection_after_aborting():
    remote = AdaRemote(SimpleNamespace(_api=None), "/x")
    closed = []
    client = SimpleNamespace(_transport=None, _mounts={})
    remote._webdav = SimpleNamespace(_client=client, close=lambda: closed.append(True))
    remote.abort_transfers()
    assert not closed                        # other threads may still use it
    with pytest.raises(Stopped):
        remote.webdav()                      # no new connection
    remote.allow_transfers()
    assert closed and remote._webdav is None  # the next transfer makes a new one


def test_changes_during_a_round_are_pending(watching):
    """Copying a large tree takes longer than looking for changes."""
    pytest.importorskip("watchdog")
    remote = Remote()
    remote.hang = True
    w = watching(remote, files=2, debounce=0.5)
    pending = []
    w.watcher.on_status = lambda s: pending.append((s.phase, w.watcher.pending))
    w.start()
    assert wait_for(lambda: remote.hanging)
    for i in range(2, 5):
        w.path(i).write_text("copied later")
    time.sleep(0.2)
    remote.hang = False
    remote.finish.set()
    assert w.reaches(Phase.IDLE)
    assert (Phase.IDLE, True) in pending and "4.txt" not in remote.files
    assert wait_for(lambda: len(remote.files) == 5)           # the next round
    assert wait_for(lambda: w.phase is Phase.IDLE and not w.watcher.pending)


def test_reading_files_is_not_a_change(tmp_path):
    pytest.importorskip("watchdog")
    (tmp_path / "f").write_text("x")
    changes = queue.Queue()
    events = LocalEvents(tmp_path, changes)
    events.start()
    try:
        time.sleep(0.2)
        (tmp_path / "f").read_text()
        time.sleep(0.3)
        assert changes.empty()
        (tmp_path / "f").write_text("y")
        assert wait_for(lambda: not changes.empty())
    finally:
        events.stop()


# ---- finishing the running transfers first ----

@pytest.mark.parametrize("how", ["stop", "pause"])
@pytest.mark.parametrize("direction", ["up", "down"])
@pytest.mark.parametrize("transfers", [1, 2])
def test_finish_running_transfers(watching, how, direction, transfers):
    remote = Remote()
    remote.hang = True
    if direction == "down":
        for i in range(6):
            remote.write(f"r{i}", b"data")
    w = watching(remote, files=6 if direction == "up" else 0, transfers=transfers).start()
    assert wait_for(lambda: remote.hanging == transfers)
    assert not w.watcher.finishing
    getattr(w.watcher, how)(finish=True)
    time.sleep(0.2)
    assert w.watcher.finishing and w.phase is Phase.SYNCING
    assert w.watcher.progress.busy_files == transfers
    remote.finish.set()
    assert w.reaches(Phase.STOPPED if how == "stop" else Phase.PAUSED)
    assert not w.watcher.finishing and remote.hanging == transfers    # no new ones
    done = remote.files if direction == "up" else list(w.root.glob("r*"))
    assert len(done) == transfers and w.syncer.changes == transfers
    if how == "pause":
        w.watcher.resume()                   # and the rest follows
        assert wait_for(lambda: len(remote.files) == 6 and w.syncer.changes == 6)


def test_stop_at_once_after_all(watching):
    remote = Remote()
    remote.hang = True
    w = watching(remote, files=6, transfers=2).start()
    assert wait_for(lambda: remote.hanging == 2)
    w.watcher.stop(finish=True)
    time.sleep(0.1)
    assert w.thread.is_alive()
    w.stop()
    assert not remote.files


def test_dcache_goes_away_while_finishing(watching):
    """One transfer notices it; the other doesn't have to wait for its own
    time limit."""
    remote = Remote()
    remote.hang = True
    gone = threading.Event()
    transfer = remote._transfer

    def first_one_breaks():
        if remote.hanging:
            transfer()
        remote.hanging += 1
        assert gone.wait(10)
        raise httpx.ReadError("connection lost")
    remote._transfer = first_one_breaks
    w = watching(remote, files=6, transfers=2).start()
    assert wait_for(lambda: remote.hanging == 2)
    w.watcher.stop(finish=True)
    remote.error = httpx.ConnectError("no route to host")
    gone.set()
    w.thread.join(3)
    assert not w.thread.is_alive() and remote.aborted.is_set()
    assert len(list(remote.uploads)) == 2    # to be removed next time


def test_change_your_mind_about_pausing(watching):
    remote = Remote()
    remote.hang = True
    w = watching(remote, files=6, transfers=2).start()
    assert wait_for(lambda: remote.hanging == 2)
    w.watcher.pause(finish=True)
    w.watcher.resume()
    remote.finish.set()
    assert wait_for(lambda: len(remote.files) == 6 and w.phase is Phase.IDLE)
    assert Phase.PAUSED not in [s.phase for s in w.seen]


# ---- many deletions ----

def question_after_deleting(w, count=8, folder=False):
    """Sync 10 files with a limit of 5 deletions, then delete some."""
    if folder:
        (w.root / "d").mkdir()
        for i in range(count):
            w.path(i).rename(w.root / "d" / f"{i}.txt")
    w.start()
    assert w.reaches(Phase.IDLE) and len(w.remote.files) == 10
    w.watcher.pause()
    assert w.reaches(Phase.PAUSED)
    for i in range(count):
        (w.root / "d" / f"{i}.txt" if folder else w.path(i)).unlink()
    if folder:
        (w.root / "d").rmdir()
    w.watcher.resume()
    assert w.reaches(Phase.CONFIRM)
    question = w.watcher.status.question
    assert len(question.in_dcache) == count and not question.locally and question.total == 10
    assert len(w.remote.files) == 10         # nothing was deleted
    return question


def test_yes_delete_them(watching):
    w = watching(Remote(), files=10, max_deletes=5)
    question = question_after_deleting(w)
    w.watcher.confirm_deletes(question)
    assert wait_for(lambda: len(w.remote.files) == 2) and w.reaches(Phase.IDLE)
    assert not w.syncer.approved             # only this time


def test_yes_is_only_for_the_files_that_were_shown(watching):
    w = watching(Remote(), files=10, max_deletes=5)
    question = question_after_deleting(w)
    w.watcher.pause()
    assert w.reaches(Phase.PAUSED)
    w.path(9).unlink()
    w.watcher.confirm_deletes(question)
    w.watcher.resume()
    assert w.reaches(Phase.CONFIRM)
    assert len(w.watcher.status.question.in_dcache) == 9 and len(w.remote.files) == 10


@pytest.mark.parametrize("folder", [False, True])
def test_no_copy_them_back(watching, folder):
    w = watching(Remote(), files=10, max_deletes=5)
    question = question_after_deleting(w, folder=folder)
    w.watcher.restore_deleted(question)
    where = w.root / "d" if folder else w.root
    assert wait_for(lambda: len(list(where.glob("[0-7].txt"))) == 8) and w.reaches(Phase.IDLE)
    assert (where / "3.txt").read_text() == "file 3" and len(w.remote.files) == 10


def test_no_after_deleting_in_dcache(watching):
    w = watching(Remote(), files=10, max_deletes=5, poll_interval=0.2).start()
    assert w.reaches(Phase.IDLE)
    for i in range(8):
        w.remote.delete(f"{i}.txt")
    assert w.reaches(Phase.CONFIRM)
    question = w.watcher.status.question
    assert len(question.locally) == 8 and w.path(3).exists()
    w.watcher.restore_deleted(question)
    assert wait_for(lambda: len(w.remote.files) == 10) and w.path(3).exists()


# ---- a refused token ----

class Refusing(Remote):
    """Refuses the token until it has been renewed ``needed`` times."""

    def __init__(self, needed):
        super().__init__()
        self.needed, self.renewed = needed, 0

    def stat(self, rel):
        if self.renewed < self.needed:
            raise AdaAuthenticationError("expired")
        return super().stat(rel)

    def renew_login(self):
        self.renewed += 1
        return True


def test_renew_a_refused_token(watching):
    w = watching(Refusing(1), files=1).start()
    assert w.reaches(Phase.IDLE) and list(w.remote.files) == ["0.txt"]
    assert w.remote.renewed == 1
    assert Phase.AUTH not in [s.phase for s in w.seen]       # so no notification


def test_a_new_token_is_refused_too(watching, monkeypatch):
    monkeypatch.setattr(Watcher, "AUTH_DELAY", 0.3)
    w = watching(Refusing(3), files=1).start()
    assert w.reaches(Phase.AUTH) and w.remote.renewed == 1   # not one after another
    assert w.reaches(Phase.IDLE) and w.remote.renewed == 3
    assert [s.phase for s in w.seen].count(Phase.AUTH) == 1


def test_no_new_token(watching, caplog):
    remote = Refusing(1)

    def renew_login():
        raise RuntimeError("no answer")
    remote.renew_login = renew_login
    w = watching(remote).start()
    assert w.reaches(Phase.AUTH) and "Can't get a new token: no answer" in caplog.text


@pytest.mark.parametrize("needed", [1, 2])
def test_renew_once_in_a_single_sync(tmp_path, needed):
    r = Running(tmp_path, Refusing(needed), files=1)
    try:
        if needed == 1:
            r.syncer.run_until_done(r.watcher.outage)
            assert list(r.remote.files) == ["0.txt"]
        else:
            with pytest.raises(AdaAuthenticationError):
                r.syncer.run_until_done(r.watcher.outage)
    finally:
        r.syncer.close()


# ---- how much space there is ----

SPACE = Space((Limit("user", 1, 2),))


def test_space_is_asked_now_and_then(watching, monkeypatch):
    remote, asked = Remote(), []
    remote.space = lambda: asked.append(1) or SPACE
    w = watching(remote, files=1).start()
    assert wait_for(lambda: w.watcher.space == SPACE)
    w.path(1).write_text("x")
    assert wait_for(lambda: "1.txt" in remote.files) and w.reaches(Phase.IDLE)
    time.sleep(0.2)
    assert len(asked) == 1
    w.watcher._space_next = 0.0
    w.path(2).write_text("x")
    assert wait_for(lambda: len(asked) == 2)


def test_syncing_does_not_wait_for_the_space(watching):
    remote, answer = Remote(), threading.Event()

    def space():
        answer.wait(5)
        raise ConnectionError("no answer")
    remote.space = space
    w = watching(remote, files=1).start()
    assert w.reaches(Phase.IDLE)
    w.path(1).write_text("x")
    assert wait_for(lambda: "1.txt" in remote.files, 3)
    answer.set()
    assert wait_for(lambda: not w.watcher._asking_space.is_alive())
    assert w.watcher.space is None and w.reaches(Phase.IDLE)


def test_space_is_asked_at_once_when_it_is_full(watching):
    remote = Remote()
    remote.space = lambda: SPACE
    remote.error = StorageFull("quota")
    w = watching(remote).start()
    assert w.reaches(Phase.FULL) and wait_for(lambda: w.watcher.space == SPACE)


# ---- what is in the trash ----

class TrashRemote(Remote):
    """Counts how often someone looks in the trash."""

    looked = 0

    def list_sizes(self, rel):
        self.looked += rel == ".dcache-sync-trash"
        return super().list_sizes(rel)

    def fill(self, name):
        self.write(f".dcache-sync-trash/1/{name}", b"12345")
        self.trashed += 1


def test_the_trash_is_counted_when_it_changes(watching, monkeypatch):
    remote = TrashRemote()
    remote.fill("a")
    w = watching(remote, files=1).start()
    assert wait_for(lambda: w.watcher.trash == Trash(1, 5))
    w.path(1).write_text("x")
    assert wait_for(lambda: "1.txt" in remote.files) and w.reaches(Phase.IDLE)
    remote.fill("b")
    w.path(2).write_text("x")
    assert wait_for(lambda: "2.txt" in remote.files) and w.reaches(Phase.IDLE)
    time.sleep(0.2)
    assert remote.looked == 1                              # not again so soon
    w.watcher._trash_next = 0.0
    w.path(3).write_text("x")
    assert wait_for(lambda: w.watcher.trash == Trash(2, 10)) and remote.looked == 2
    for path in [p for p in remote.files if "trash" in p]:
        del remote.files[path]
    w.watcher.trash_changed()
    assert wait_for(lambda: w.watcher.trash == Trash(0, 0))


def test_the_trash_is_emptied_while_it_is_counted(watching):
    remote, go = TrashRemote(), threading.Event()
    remote.fill("a")
    real = remote.list_sizes

    def slow(rel):
        found = real(rel)
        go.wait(5)
        return found
    remote.list_sizes = slow
    w = watching(remote).start()
    assert wait_for(lambda: remote.looked == 1) and w.reaches(Phase.IDLE)
    del remote.files[".dcache-sync-trash/1/a"]
    w.watcher.trash_changed()
    time.sleep(0.1)
    go.set()
    assert wait_for(lambda: remote.looked == 2 and w.watcher.trash == Trash(0, 0))


def test_counting_the_trash_fails(watching):
    remote = TrashRemote()

    def fail(rel):
        remote.looked += 1
        raise ConnectionError("no answer")
    remote.list_sizes = fail
    w = watching(remote, files=1).start()
    assert wait_for(lambda: remote.looked == 1) and w.reaches(Phase.IDLE)
    assert w.watcher.trash is None and wait_for(lambda: w.watcher._trash_next > 0)


def test_emptying_the_trash_when_it_is_full(watching, monkeypatch):
    monkeypatch.setattr(outage, "SLICE", 0.05)
    monkeypatch.setattr(outage, "FIRST_DELAY", 0.5)
    remote = TrashRemote()
    remote.fill("a")
    remote.error = StorageFull("quota")
    w = watching(remote).start()
    assert w.reaches(Phase.FULL)
    remote.error = None
    w.watcher.trash_changed()                              # doesn't wait for FULL_DELAY
    assert w.reaches(Phase.IDLE)


def test_resume_while_files_are_being_finished(watching):
    """Others don't have to wait for a file that hangs."""
    remote = Remote()
    remote.hang = True
    w = watching(remote, files=6, transfers=2).start()
    assert wait_for(lambda: remote.hanging == 2)
    w.watcher.pause(finish=True)
    assert w.watcher.finishing
    w.watcher.resume()
    assert not w.watcher.finishing and w.phase is Phase.SYNCING
    # One of the two is ready: the next one starts, in the same round.
    remote.hang = False
    remote.finish.set()
    assert w.reaches(Phase.IDLE)
    assert sorted(remote.files) == [f"{i}.txt" for i in range(6)]
    assert Phase.PAUSED not in [s.phase for s in w.seen]
    assert [s.phase for s in w.seen].count(Phase.SYNCING) == 1


def test_one_file_hangs_after_resuming(watching):
    remote, go = Remote(), threading.Event()
    real = remote.put

    def put(local_path, rel):
        real(local_path, rel)
        if rel.endswith("0.txt"):
            go.wait(10)
    remote.put = put
    w = watching(remote, files=6, transfers=2)
    w.syncer.on_activity = lambda activity: None
    w.start()
    assert wait_for(lambda: any(p.endswith("-0.txt") for p in remote.files))
    w.watcher.pause(finish=True)
    w.watcher.resume()
    assert wait_for(lambda: len([p for p in remote.files if "-up-" not in p]) == 5, 5)
    assert "0.txt" not in remote.files
    go.set()
    assert w.reaches(Phase.IDLE) and "0.txt" in remote.files


def test_pause_again_after_resuming(watching):
    remote = Remote()
    remote.hang = True
    w = watching(remote, files=6, transfers=2).start()
    assert wait_for(lambda: remote.hanging == 2)
    for _ in range(3):
        w.watcher.pause(finish=True)
        w.watcher.resume()
    w.watcher.pause(finish=True)
    remote.finish.set()
    assert w.reaches(Phase.PAUSED) and remote.hanging == 2
    w.watcher.resume()
    assert w.reaches(Phase.IDLE)


def test_stop_now_after_all(watching):
    remote = Remote()
    remote.hang = True
    w = watching(remote, files=6, transfers=2).start()
    assert wait_for(lambda: remote.hanging == 2)
    w.watcher.pause(finish=True)
    w.watcher.pause()
    assert w.reaches(Phase.PAUSED) and not remote.files


def test_the_reason_is_logged_while_finishing(watching, caplog):
    caplog.set_level("INFO")
    remote, go = Remote(), threading.Event()

    def put(local_path, rel):
        go.wait(10)
        raise AdaAPIError("the pool is busy", 500)
    remote.put = put
    w = watching(remote, files=1).start()
    assert wait_for(lambda: w.watcher.progress and w.watcher.progress.busy_files)
    w.watcher.pause(finish=True)
    go.set()
    assert w.reaches(Phase.PAUSED) and "the pool is busy" in caplog.text


def test_waiting_for_dcache_to_confirm():
    now = [0.0]
    p = Progress("Uploaded", 0, 2, 200, clock=lambda: now[0], kind="upload")
    p.begin(100)
    p.add(100)
    assert p.info().waiting_files == 0
    now[0] = 20
    assert (p.info().waiting_files, p.info().waiting_seconds) == (1, 20)
    assert p.report().endswith("waiting for dCache to confirm 1 file(s)")
    p.kind = "download"
    assert p.info().waiting_files == 0


def test_restored_files_are_synced_at_once(watching):
    remote = TrashRemote()
    w = watching(remote).start()
    assert w.reaches(Phase.IDLE)
    remote.write("back.txt", b"x")
    w.watcher.trash_changed(restored=True)
    assert wait_for(lambda: (w.root / "back.txt").exists())


def test_others_change_the_trash(watching, monkeypatch):
    remote = TrashRemote()
    remote.fill("a")
    w = watching(remote).start()
    assert wait_for(lambda: w.watcher.trash == Trash(1, 5))
    del remote.files[".dcache-sync-trash/1/a"]
    w.watcher._trash_next = w.watcher._trash_old = 0.0     # an hour later
    w.watcher.queue.put(READY)
    assert wait_for(lambda: w.watcher.trash == Trash(0, 0))


def test_what_was_seen_is_newer_than_what_was_counted(watching):
    remote, go = TrashRemote(), threading.Event()
    remote.fill("a")
    real = remote.list_sizes

    def slow(rel):
        found = real(rel)
        go.wait(5)
        return found
    remote.list_sizes = slow
    w = watching(remote).start()
    assert wait_for(lambda: remote.looked == 1)
    w.watcher.trash_seen(Trash(0, 0))
    go.set()
    assert wait_for(lambda: w.watcher._trash_counted is not None)
    assert w.watcher.trash == Trash(0, 0)
