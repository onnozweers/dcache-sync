"""What a user interface needs: status, progress, pausing, stopping, and the
question about many deletions."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from ada.exceptions import AdaAPIError, AdaAuthenticationError

from dcache_sync import outage
from dcache_sync.config import Config
from dcache_sync.errors import Stopped
from dcache_sync.progress import Progress
from dcache_sync.remote import AdaRemote
from dcache_sync.status import Phase
from dcache_sync.sync import Syncer
from dcache_sync.watch import Watcher

from fake_remote import FakeRemote


class Remote(FakeRemote):
    """Can be told to fail, or to hang in transfers until they're aborted."""

    def __init__(self):
        super().__init__()
        self.error = None
        self.hang = False
        self.hanging = 0
        self.aborted = threading.Event()

    def stat(self, rel):
        if self.error:
            raise self.error
        return super().stat(rel)

    def _transfer(self):
        if self.hang:
            self.hanging += 1
            assert self.aborted.wait(10), "not broken off"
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
        options = {"settle_time": 0, "debounce": 0.05, **options}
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
    remote._webdav = SimpleNamespace(close=lambda: closed.append(True))
    remote.abort_transfers()
    assert closed
    with pytest.raises(Stopped):
        remote.webdav()                      # no new connection
    remote.allow_transfers()
    assert remote._webdav is None            # the next transfer makes a new one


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
