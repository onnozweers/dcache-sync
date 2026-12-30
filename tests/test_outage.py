"""dCache that goes away and comes back, full storage, and the folder lock."""

from __future__ import annotations

import errno
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from ada.exceptions import AdaAPIError, AdaAuthenticationError, AdaForbiddenError

import dcache_sync.executor as executor
import dcache_sync.watch as watch
from dcache_sync import cli, outage
from dcache_sync.config import Config
from dcache_sync.errors import Kind, ServerUnavailable, StorageFull, classify
from dcache_sync.lock import AlreadyRunning, FolderLock
from dcache_sync.outage import Outage
from dcache_sync.remote import AdaRemote
from dcache_sync.status import Phase
from dcache_sync.sync import Syncer
from dcache_sync.watch import Watcher

from fake_remote import FakeRemote

GONE = httpx.ConnectError("no route to host")


class Clock:
    """A clock that runs only while something sleeps."""

    def __init__(self):
        self.now = 1_000_000.0
        self.on_sleep = lambda: None

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.on_sleep()


class Unreliable(FakeRemote):
    def __init__(self):
        super().__init__()
        self.down = None                 # the error for every request
        self.put_error = lambda rel: None

    def _check(self):
        if self.down:
            raise self.down

    def stat(self, rel):
        self._check()
        return super().stat(rel)

    def list_dir(self, rel):
        self._check()
        return super().list_dir(rel)

    def delete(self, rel, is_dir=False):
        self._check()
        super().delete(rel, is_dir)

    def put(self, local_path, rel):
        self._check()
        super().put(local_path, rel)
        error = self.put_error(rel)
        if error:
            raise error


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(executor, "RETRY_DELAYS", (0.01, 0.01, 0.01))


def make(tmp_path, remote, files=0, **options):
    root = tmp_path / "box"
    root.mkdir()
    config = Config(remote_root="/x", settle_time=0, debounce=0.05, **options)
    config.save(root)
    for i in range(files):
        (root / f"{i}.txt").write_text(f"file {i}")
    time.sleep(0.01)
    return root, Syncer(root, config, remote)


def make_outage(remote, clock, **kwargs):
    return Outage(remote.is_online, clock=clock, sleep=clock.sleep, **kwargs)


def leftovers(remote):
    return [f for f in remote.files if ".dcache-sync" in f]


# ---- what errors mean ----

@pytest.mark.parametrize("exc, kind", [
    (GONE, Kind.OFFLINE),
    (httpx.ReadTimeout("silence"), Kind.OFFLINE),
    (AdaAPIError("x", 503), Kind.OFFLINE),
    (AdaAPIError("x", 500), Kind.TEMPORARY),
    (AdaAPIError("Quota exceeded", 507), Kind.FULL),
    (AdaAPIError("Unable to ready file for access", 507), Kind.TEMPORARY),
    (OSError(errno.ENOSPC, "disk full"), Kind.FULL),
    (AdaAuthenticationError("expired"), Kind.AUTH),
    (AdaForbiddenError("no"), Kind.OTHER),
    (PermissionError("no"), Kind.OTHER),
])
def test_classify(exc, kind):
    assert classify(exc) is kind
    try:
        raise RuntimeError("wrapped") from exc
    except RuntimeError as wrapped:
        assert classify(wrapped) is kind


def test_a_login_page_is_not_an_answer_from_dcache():
    api = SimpleNamespace(get=lambda *a, **k: "<html>Welcome to the train</html>")
    remote = AdaRemote(SimpleNamespace(_api=api), "/x")
    with pytest.raises(ServerUnavailable):
        remote.stat("f")
    assert not remote.is_online()


def test_noticing_an_outage_works_with_the_installed_ada(tmp_path):
    """With Ada before 1.1.3, dCache always seemed to be online."""
    from ada import AdaClient

    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login x password x\n")
    netrc.chmod(0o600)
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]       # nothing listens here afterwards
    client = AdaClient(api=f"https://127.0.0.1:{port}/api/v1", netrc=str(netrc))
    remote = AdaRemote(client, "/x")
    with pytest.raises(httpx.ConnectError):
        remote.probe()
    assert not remote.is_online()
    remote.close()


# ---- waiting ----

def test_a_working_day_of_maintenance(tmp_path, caplog):
    remote, clock = Unreliable(), Clock()
    root, syncer = make(tmp_path, remote, files=5)
    remote.down, end = AdaAPIError("maintenance", 503), clock.now + 8 * 3600
    checks = []

    def on_sleep():
        if clock.now >= end:
            remote.down = None
    clock.on_sleep = on_sleep
    probe = remote.probe
    remote.probe = lambda: (checks.append(clock.now), probe())
    result = syncer.run_until_done(make_outage(remote, clock, max_time=12 * 3600))
    assert not result.report.errors and len(remote.files) == 5
    assert 90 < len(checks) < 140            # about every 5 minutes
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(messages) == 2                # once offline, once back
    assert "at most 12 h" in messages[0] and "after 8 h" in messages[1]


def test_sync_gives_up_in_the_end(tmp_path):
    remote, clock = Unreliable(), Clock()
    root, syncer = make(tmp_path, remote, files=1)
    remote.down, start = GONE, clock.now
    with pytest.raises(ServerUnavailable):
        syncer.run_until_done(make_outage(remote, clock, max_time=12 * 3600))
    assert 12 * 3600 <= clock.now - start < 12.2 * 3600


def test_sync_also_gives_up_if_only_transfers_fail(tmp_path):
    """The REST API answers, but the WebDAV door doesn't work."""
    remote, clock = Unreliable(), Clock()
    remote.put_error = lambda rel: AdaAPIError("door is ill", 500)
    root, syncer = make(tmp_path, remote, files=12)
    start = clock.now

    def on_sleep():
        assert clock.now - start < 13 * 3600, "goes on forever"
    clock.on_sleep = on_sleep
    with pytest.raises(ServerUnavailable):
        syncer.run_until_done(make_outage(remote, clock, max_time=12 * 3600))
    assert clock.now - start >= 12 * 3600


def test_try_at_once_after_sleep_or_a_local_change():
    clock, online = Clock(), []
    out = Outage(lambda: online.append(clock.now) or True, clock=clock, sleep=clock.sleep)
    out._delay, start = 300, clock.now
    assert out.wait("offline")
    assert online[-1] - start > 200

    out._delay, start = 300, clock.now
    clock.on_sleep = lambda: setattr(clock, "now", clock.now + 3600)     # lid closed
    assert out.wait("offline")
    assert online[-1] - start < 3700

    clock.on_sleep = lambda: None
    out.wake = lambda: True
    out._delay, start = 300, clock.now
    assert out.wait("offline")
    assert online[-1] - start <= outage.FIRST_DELAY + outage.SLICE


# ---- going away halfway ----

@pytest.mark.parametrize("transfers", [1, 4])
def test_dcache_goes_away_during_transfers(tmp_path, transfers):
    remote, clock = Unreliable(), Clock()
    root, syncer = make(tmp_path, remote, files=30, transfers=transfers,
                        small_transfers=transfers)
    puts, changed = [], []

    def put_error(rel):
        puts.append(rel)
        if len(puts) == 10:
            remote.down = GONE               # leaves its temporary file behind
            return GONE
    remote.put_error = put_error

    def back():
        assert len(puts) < 10 + transfers    # nothing new was started
        assert leftovers(remote)
        # Not one that is in dCache without us knowing: that would become a conflict.
        changed.append(min(syncer.state.base()))
        (root / changed[0]).write_text("changed on the way")
        remote.down = None
    clock.on_sleep = back
    result = syncer.run_until_done(make_outage(remote, clock))
    # A file that was just moved into place when dCache went away is not
    # uploaded again, and not counted.
    assert not result.report.errors and 30 - transfers < syncer.changes <= 31
    assert sorted(remote.files) == sorted(f"{i}.txt" for i in range(30))
    assert remote.read(changed[0]) == b"changed on the way"
    assert not list(remote.uploads) and not syncer.round().plan.work


def test_an_outage_is_never_seen_as_deleted(tmp_path):
    remote = Unreliable()
    root, syncer = make(tmp_path, remote, files=5)
    syncer.round()
    remote.down = GONE
    with pytest.raises(ServerUnavailable):
        syncer.round()
    assert len(list(root.glob("*.txt"))) == 5
    remote.down = None
    assert not syncer.round().plan.work


# ---- errors that aren't about the network ----

def test_a_temporary_error_is_tried_again(tmp_path):
    remote, failures = Unreliable(), []

    def put_error(rel):
        if rel.endswith("-3.txt") and len(failures) < 2:
            failures.append(rel)
            return AdaAPIError("internal error", 500)
    remote.put_error = put_error
    root, syncer = make(tmp_path, remote, files=5)
    result = syncer.round()
    assert len(failures) == 2 and not result.report.errors and not leftovers(remote)
    assert len(remote.files) == 5


def test_stop_when_every_transfer_fails(tmp_path):
    remote, tried = Unreliable(), []
    remote.put_error = lambda rel: tried.append(rel) or AdaAPIError("door is ill", 500)
    root, syncer = make(tmp_path, remote, files=100)
    with pytest.raises(ServerUnavailable, match="everything fails"):
        syncer.round()
    assert len(tried) < 20 and not remote.files


def test_full_storage_stops_the_round(tmp_path, capsys, monkeypatch):
    remote, tried = Unreliable(), []
    remote.put_error = lambda rel: tried.append(rel) or AdaAPIError("Quota exceeded", 507)
    root, syncer = make(tmp_path, remote, files=50)
    with pytest.raises(StorageFull, match="Quota exceeded"):
        syncer.round()
    assert len(tried) < 10 and not remote.files
    monkeypatch.setattr(cli, "connect", lambda config: remote)
    assert cli.main(["sync", str(root)]) == 2
    assert "No space left" in capsys.readouterr().err


def test_unavailable_is_not_called_on_tape(tmp_path):
    remote = Unreliable()
    entry = AdaRemote(SimpleNamespace(_api=None), "/x")._entry(
        "f", {"fileType": "REGULAR", "size": 1, "fileLocality": "UNAVAILABLE", "pnfsId": "1",
              "checksums": [{"type": "ADLER32", "value": "00620062"}]})
    assert entry.unavailable and not entry.online
    remote.list_dir = lambda rel: [entry]
    root, syncer = make(tmp_path, remote)
    assert ["temporarily" in s.reason for s in syncer.round().plan.skipped] == [True]


# ---- watch ----

def wait_for(condition, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def run_watch(monkeypatch):
    monkeypatch.setattr(outage, "FIRST_DELAY", 0.1)
    monkeypatch.setattr(outage, "SLICE", 0.05)
    running = []

    def start(syncer):
        watcher = Watcher(syncer)
        watcher.outage._delay = 0.1
        thread = threading.Thread(target=watcher.run, daemon=True)
        thread.start()
        running.append((watcher, thread))
        return watcher
    yield start
    for watcher, thread in running:
        watcher.stop()
        thread.join(5)
        assert not thread.is_alive()


def test_watch_started_offline(tmp_path, run_watch):
    remote = Unreliable()
    root, syncer = make(tmp_path, remote, files=2)
    remote.down = GONE
    run_watch(syncer)
    time.sleep(0.5)
    (root / "new.txt").write_text("made offline")
    remote.down = None
    assert wait_for(lambda: len(remote.files) == 3 and not leftovers(remote))


@pytest.mark.parametrize("error, delay", [
    (AdaAuthenticationError("not yet"), "AUTH_DELAY"),
    (AdaAPIError("Quota exceeded", 507), "FULL_DELAY"),
])
def test_watch_goes_on_after(tmp_path, run_watch, monkeypatch, error, delay):
    monkeypatch.setattr(Watcher, delay, 0.1)
    remote, tried = Unreliable(), []
    remote.put_error = lambda rel: tried.append(rel) or (error if len(tried) < 4 else None)
    root, syncer = make(tmp_path, remote, files=1)
    run_watch(syncer)
    assert wait_for(lambda: list(remote.files) == ["0.txt"])


class Events:
    """Stand-in for RemoteEvents."""

    error = None
    #: Subscribing waits for this.
    go = threading.Event()

    def __init__(self, *args):
        self.subscribed, self.asked, self.stopped = {}, [], False

    def ensure(self, dirs):
        assert self.go.wait(10)
        self.asked.append(dirs)
        if self.error:
            raise self.error

    start_channel = ensure

    def start(self):
        pass

    def stop(self):
        self.stopped = True

    def is_alive(self):
        return not self.stopped


@pytest.fixture
def events(monkeypatch):
    monkeypatch.setattr(Events, "go", threading.Event())
    monkeypatch.setattr(Events, "error", None)
    monkeypatch.setattr(watch, "RemoteEvents", Events)
    monkeypatch.setattr(watch, "AdaRemote", FakeRemote)
    monkeypatch.setattr(Events, "STOP_TIME", 1, raising=False)
    yield Events
    Events.go.set()


def test_events_come_back(tmp_path, events, monkeypatch):
    root, syncer = make(tmp_path, FakeRemote())
    syncer.scan_remote()
    watcher = Watcher(syncer)

    def update():
        watcher._update_events()
        if watcher._subscribing:
            watcher._subscribing.join()
        watcher._use_subscriptions()

    made, real = [], events.__init__
    monkeypatch.setattr(events, "__init__", lambda self, *a: (real(self), made.append(self))[0])
    events.go.set()
    events.error = watch.EventsUnavailable("offline")
    update()
    assert watcher.events is None and watcher._events_next > time.monotonic() + 50
    assert made[0].stopped                   # it was listening already
    events.error = None
    update()
    assert watcher.events is None            # not all the time
    watcher._events_next = 0
    update()
    first = watcher.events
    assert first is not None
    watcher.outage._since = time.time()      # an outage ends
    watcher._works_again()
    assert first.stopped
    update()
    assert watcher.events not in (None, first)


def test_sync_while_subscribing(tmp_path, events, run_watch):
    remote = FakeRemote()
    root, syncer = make(tmp_path, remote, files=1)
    watcher = run_watch(syncer)
    assert wait_for(lambda: watcher._subscribing is not None)
    (root / "sub").mkdir()
    (root / "sub/new.txt").write_text("x")
    assert wait_for(lambda: "sub/new.txt" in remote.files)
    assert watcher.events is None and watcher._subscribing.is_alive()
    events.go.set()
    # Also for the folder that was made meanwhile.
    assert wait_for(lambda: watcher.events and {"", "sub"} in watcher.events.asked)


def test_stop_while_subscribing(tmp_path, events, run_watch):
    root, syncer = make(tmp_path, FakeRemote(), files=1)
    watcher = run_watch(syncer)
    assert wait_for(lambda: watcher._subscribing is not None)
    job = watcher._subscribing
    watcher.stop()
    assert wait_for(lambda: watcher.status.phase is Phase.STOPPED)
    assert job.events.stopped and watcher.events is None


# ---- the lock ----

HOLD = "import sys, time; from pathlib import Path; from dcache_sync.lock import FolderLock\n" \
       "with FolderLock(Path(sys.argv[1])): print('locked', flush=True); time.sleep(60)"


def test_only_one_at_a_time(tmp_path, monkeypatch, capsys):
    remote = Unreliable()
    root, syncer = make(tmp_path, remote, files=1)
    monkeypatch.setattr(cli, "connect", lambda config: remote)
    other = subprocess.Popen([sys.executable, "-c", HOLD, str(root)], stdout=subprocess.PIPE)
    try:
        assert other.stdout.readline() == b"locked\n"
        for command in ("sync", "watch"):
            assert cli.main([command, str(root)]) == 2
            assert f"already running for '{root}' (process {other.pid})" in capsys.readouterr().err
        assert not remote.files
        assert cli.main(["status", str(root)]) == 0
    finally:
        other.kill()                         # as in kill -9
        other.wait()
        other.stdout.close()
    assert cli.main(["sync", str(root)]) == 0
    assert remote.files


def test_lock_can_be_used_again(tmp_path):
    root, _ = make(tmp_path, FakeRemote())
    for _ in range(2):
        with FolderLock(root) as lock:
            assert lock.path.read_text() == f"{os.getpid()}\n"
            with pytest.raises(AlreadyRunning):
                FolderLock(root).__enter__()
