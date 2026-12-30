"""Doing less at a time while dCache has a queue."""

from __future__ import annotations

import logging
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from ada.exceptions import AdaAPIError, AdaForbiddenError, AdaNotFoundError

import dcache_sync.executor as executor
from dcache_sync.config import Config
from dcache_sync.errors import Stopped
from dcache_sync.movers import BUFFERS, Movers, Slots
from dcache_sync.progress import Progress
from dcache_sync.remote import AdaRemote
from dcache_sync.sync import Syncer

from fake_remote import FakeRemote


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class DCache:
    """Its answers about queues, and the time."""

    def __init__(self):
        self.clock = Clock()
        self.movers = Movers(tick=0, clock=self.clock)
        self.queued = {"pools": 0, "other": 0}
        self.asked = []

    def folder(self, *names, movers=None):
        def ask(name):
            self.asked.append(name)
            if isinstance(self.queued[name], Exception):
                raise self.queued[name]
            return self.queued[name]
        return Slots(movers or self.movers, lambda: list(names) or None, ask)

    def later(self, seconds):
        self.clock.now += seconds
        self.movers.look()


@pytest.fixture
def dcache():
    return DCache()


class Transfer(threading.Thread):
    """A transfer in its own thread, that starts when we say so."""

    def __init__(self, folder, most=8):
        super().__init__(daemon=True)
        self.folder, self.most = folder, most
        self.entered, self.started, self.answered, self.finish = (
            threading.Event() for _ in range(4))
        self.stopped = False
        self.start()

    def run(self):
        if not self.folder.enter(self.most, lambda: self.stopped):
            return
        self.folder.request()
        self.entered.set()
        self.started.wait(10)
        self.folder.answered()
        self.answered.set()
        self.finish.wait(10)
        self.folder.leave()

    def begin(self):
        self.started.set()
        assert self.answered.wait(5)

    def done(self):
        self.started.set()
        self.finish.set()
        self.join(5)
        assert not self.is_alive()


def in_order(folder, count, most=8):
    """Transfers that come one after the other."""
    result, slots = [], folder.movers._slots
    for _ in range(count):
        before = len(slots)
        result.append(Transfer(folder, most))
        until(lambda: len(slots) > before)
    return result


def until(condition):
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end
        time.sleep(0.005)


def runs(transfer, seconds=5):
    return transfer.entered.wait(seconds)


def test_less_and_more_again(dcache, caplog):
    caplog.set_level(logging.INFO)
    folder = dcache.folder("pools")
    first = [Transfer(folder) for _ in range(4)]
    assert all(map(runs, first))
    dcache.queued["pools"] = 12
    dcache.later(9)
    assert not dcache.asked and folder.busy() == (None, 0)
    dcache.later(2)
    assert dcache.asked == ["pools"] and folder.busy() == (1, 12)

    # Nothing is broken off, and the next one waits for all of them.
    waiting = in_order(folder, 8)
    for t in first[:3]:
        t.done()
    assert not any(runs(t, 0.05) for t in waiting)
    first[3].done()
    assert runs(waiting[0]) and not any(runs(t, 0.05) for t in waiting[1:])
    waiting[0].begin()

    dcache.queued["pools"] = 0
    dcache.later(30)
    assert len(dcache.asked) == 1            # at most once per minute
    dcache.later(31)
    assert folder.busy() == (2, 0) and runs(waiting[1]) and not runs(waiting[2], 0.05)
    waiting[1].begin()
    dcache.later(61)
    assert folder.busy() == (4, 0) and all(map(runs, waiting[2:4]))
    for t in waiting[2:4]:
        t.begin()
    dcache.later(61)
    assert folder.busy() == (None, 0) and all(map(runs, waiting))
    for t in waiting:
        t.done()
    assert [r.message for r in caplog.records] == [
        "dCache is busy (12 transfer(s) waiting in poolgroup 'pools'); "
        "transferring one file at a time.",
        "dCache is not busy any more; transferring as usual."]


def test_no_remaining_time_while_everything_waits(dcache):
    folder = dcache.folder("pools")
    progress = Progress("Uploaded", 0, 10, 10_000, clock=dcache.clock, kind="upload")
    progress.slots = folder

    def left():
        info = progress.info()
        return info.seconds_left, info.busy_seconds_left, progress.report().split(", ")[-1]
    for start in (True, False):              # one file is ready, the next one waits
        assert folder.enter(4, lambda: False)
        folder.request()
        progress.begin(1000)
        dcache.later(5)
        if start:
            folder.answered()
            progress.add(1000)
            progress.end()
            folder.leave()
    assert None not in left()[:2] and left()[2].endswith(" left")
    dcache.later(5)
    assert left() == (None, None, "waiting for dCache")
    folder.answered()                        # it starts
    assert None not in left()[:2] and left()[2].endswith(" left")


def test_everything_waits_for_another_folder(dcache):
    one, two = dcache.folder("pools"), dcache.folder("pools")
    assert not two.stalled()                 # it has nothing to do
    first, extra = Transfer(one), Transfer(two)
    assert runs(first) and runs(extra)
    dcache.queued["pools"] = 3
    dcache.later(11)                         # now both know their poolgroup
    dcache.later(1)
    extra.done()
    second = Transfer(two)
    assert not runs(second, 0.05) and one.stalled() and not two.stalled()
    dcache.later(10)
    assert one.stalled() and two.stalled()
    first.begin()
    assert not one.stalled() and two.stalled()
    first.done()
    assert runs(second) and not two.stalled()
    second.begin()
    second.done()
    assert not two.stalled()                 # just between two files


def test_a_new_queue(dcache):
    folder = dcache.folder("pools")
    t = Transfer(folder)
    assert runs(t)
    dcache.queued["pools"] = 1
    dcache.later(11)
    t.begin()
    dcache.queued["pools"] = 0
    dcache.later(61)
    assert folder.busy()[0] == 2
    dcache.queued["pools"] = 5
    dcache.later(61)
    assert folder.busy() == (1, 5)
    t.done()


def test_slow_without_a_queue(dcache):
    """Then it's something else. But the numbers may be old, so ask again."""
    folder = dcache.folder("pools")
    t = Transfer(folder)
    assert runs(t)
    dcache.later(40)
    dcache.later(10)
    assert folder.busy() == (None, 0) and len(dcache.asked) == 1
    dcache.queued["pools"] = 4
    dcache.later(51)
    assert folder.busy() == (1, 4)
    dcache.queued["pools"] = 0
    dcache.later(61)
    assert folder.busy() == (1, 0)           # still not started: don't add another one
    t.done()


def test_no_questions_when_all_goes_well(dcache):
    folder = dcache.folder("pools")
    t = Transfer(folder)
    assert runs(t)
    t.begin()
    dcache.later(1000)
    t.done()
    dcache.later(1000)
    assert not dcache.asked


def test_waiting_for_the_checksum_is_not_a_queue(dcache):
    folder = dcache.folder("pools")
    t = Transfer(folder)
    assert runs(t)
    slot, = folder._mine.values()
    slot.sent = 2 * BUFFERS
    dcache.later(600)
    assert not dcache.asked
    slot.sent = BUFFERS // 2                 # may still be in the buffers
    dcache.later(1)
    assert dcache.asked
    t.done()


def test_folders_share_a_poolgroup(dcache):
    a, b, other = dcache.folder("pools"), dcache.folder("pools"), dcache.folder("other")
    first, elsewhere = Transfer(a), Transfer(other)
    assert runs(first) and runs(elsewhere)
    elsewhere.begin()
    dcache.queued["pools"] = 3
    dcache.later(11)
    # b has seen nothing of it yet, until it's asked for its poolgroup.
    extra = Transfer(b)
    assert runs(extra)
    dcache.later(1)
    turns = [*in_order(a, 1), *in_order(b, 1), *in_order(a, 1)]
    free = [Transfer(other) for _ in range(3)]
    assert all(map(runs, free))              # another poolgroup
    first.done()
    assert not runs(turns[0], 0.05)
    extra.done()
    for i, t in enumerate(turns):            # in the order in which they came
        assert runs(t) and not any(runs(x, 0.05) for x in turns[i + 1:])
        t.done()
    for t in (elsewhere, *free):
        t.done()


def test_more_poolgroups(dcache):
    folder = dcache.folder("pools", "other")
    t = Transfer(folder)
    assert runs(t)
    dcache.queued["other"] = 2
    dcache.later(11)
    assert sorted(dcache.asked) == ["other", "pools"] and folder.busy() == (1, 2)
    t.done()


@pytest.mark.parametrize("problem", ["poolgroup", "refused", "error"])
def test_dcache_does_not_tell(dcache, problem):
    folder = dcache.folder(*([] if problem == "poolgroup" else ["pools"]))
    dcache.queued["pools"] = None if problem == "refused" else ConnectionError("no answer")
    first = Transfer(folder)
    assert runs(first)
    dcache.later(11)
    assert folder.busy() == (None, 0)
    dcache.later(20)
    assert folder.busy() == (1, 0)
    second = Transfer(folder)
    dcache.later(61)
    assert folder.busy() == (1, 0) and not runs(second, 0.05)
    first.done()
    assert runs(second)
    second.begin()
    dcache.later(61)
    assert folder.busy() == (2, 0)
    assert len(dcache.asked) == {"poolgroup": 0, "refused": 1, "error": 3}[problem]
    second.done()


def test_stop_while_waiting(dcache):
    folder = dcache.folder("pools")
    first = Transfer(folder)
    assert runs(first)
    dcache.queued["pools"] = 1
    dcache.later(11)
    second, third = Transfer(folder), Transfer(folder)
    assert not runs(second, 0.05)
    second.stopped = True
    folder.wake()
    second.join(5)
    assert not second.is_alive()
    first.done()
    assert runs(third)                       # nothing is left of the second one
    third.done()
    assert not dcache.movers._slots


def test_it_looks_by_itself():
    dcache = DCache()
    movers = Movers(tick=0.01, clock=dcache.clock)
    folder = dcache.folder("pools", movers=movers)
    dcache.queued["pools"] = 1
    t = Transfer(folder)
    assert runs(t)
    dcache.clock.now += 11
    until(lambda: folder.busy() == (1, 1))
    t.done()
    until(lambda: movers._thread is None)    # no thread while there is nothing to do


# ---- in a round ----

class CountingRemote(FakeRemote):
    def __init__(self, dcache, limit):
        super().__init__()
        self.slots = dcache.folder("pools")
        self.slots.groups[0].limit = limit
        self.lock = threading.Lock()
        self.running = self.most = 0
        self.on_put = lambda: time.sleep(0.01)

    def put(self, local_path, rel):
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
        try:
            self.on_put()
            super().put(local_path, rel)
        finally:
            with self.lock:
                self.running -= 1


def make(tmp_path, remote, name="a", files=12):
    root = tmp_path / name
    root.mkdir()
    for i in range(files):
        (root / f"{name}{i}").write_bytes(b"x" * (10 if i % 2 else executor.SMALL + 1))
    config = Config(remote_root="/x", settle_time=0, transfers=4, small_transfers=8)
    config.save(root)
    return Syncer(root, config, remote)


@pytest.mark.parametrize("limit", [None, 1, 2])
def test_a_round(tmp_path, dcache, limit):
    remote = CountingRemote(dcache, limit)
    syncer = make(tmp_path, remote)
    syncer.round()
    assert len(remote.files) == 12 and not dcache.movers._slots
    assert remote.most == limit if limit else remote.most > 2


def test_a_round_is_ready_while_another_folder_transfers(tmp_path, dcache):
    """The workers that wait for their turn have nothing left to do."""
    remote = CountingRemote(dcache, 1)
    other = []

    def on_put():
        if not other:                        # comes after our second worker, and takes long
            until(lambda: len(dcache.movers._slots) == 2)
            other.extend(in_order(remote.slots, 1))
    remote.on_put = on_put
    syncer = make(tmp_path, remote, files=2)
    thread = threading.Thread(target=syncer.round, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive() and len(remote.files) == 2
    assert runs(other[0])
    other[0].done()


@pytest.mark.parametrize("finish", [True, False])
def test_stop_a_round_that_waits(tmp_path, dcache, finish):
    remote = CountingRemote(dcache, 1)
    busy = Transfer(remote.slots)            # of another folder
    assert runs(busy)
    syncer = make(tmp_path, remote)
    result = []

    def work():
        try:
            syncer.round()
        except Stopped:
            result.append("stopped")
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    until(lambda: len(dcache.movers._slots) >= 2)
    syncer.cancel(finish)
    thread.join(5)
    assert result == ["stopped"] and not remote.files
    busy.done()


def test_pause_and_go_on(tmp_path, dcache):
    remote = CountingRemote(dcache, 1)
    gate, begun = threading.Event(), threading.Event()
    remote.on_put = lambda: (begun.set(), gate.wait(5))
    syncer = make(tmp_path, remote)
    thread = threading.Thread(target=syncer.round, daemon=True)
    thread.start()
    assert begun.wait(5)
    syncer.cancel(finish=True)
    assert syncer.resume()
    gate.set()
    thread.join(10)
    assert not thread.is_alive() and len(remote.files) == 12 and remote.most == 1


# ---- a real connection, and the answers of dCache ----

def pool(queued):
    return {"mover": {"active": 100, "maxActive": 100, "queued": queued}}


@pytest.mark.parametrize("answer, result", [
    ({"costDataForPools": {"a": pool(3), "b": pool(4)}}, 7),
    ({"costDataForPools": {}}, LookupError),
    (AdaForbiddenError("no"), None),
    (AdaAPIError("busy", status_code=503), AdaAPIError)])
def test_the_number_of_waiting_movers(answer, result):
    asked = []

    def get(endpoint):
        asked.append(endpoint)
        if isinstance(answer, Exception):
            raise answer
        return answer
    remote = AdaRemote(SimpleNamespace(_api=SimpleNamespace(get=get)), "/x")
    if isinstance(result, type):
        with pytest.raises(result):
            remote.slots.ask_queued("my pools")
    else:
        assert remote.slots.ask_queued("my pools") == result
    assert asked == ["poolgroups/my%20pools/queues"]


def test_the_poolgroups():
    def none(path):
        raise AdaNotFoundError("No storage class")
    client = SimpleNamespace(_api=None, poolgroups_for_path=lambda path: [path])
    assert AdaRemote(client, "/x").slots.ask_poolgroups() == ["/x"]
    client.poolgroups_for_path = none
    assert AdaRemote(client, "/x").slots.ask_poolgroups() is None


@pytest.mark.parametrize("method, size, status", [
    ("PUT", 100, 200), ("PUT", 60_000_000, 200), ("GET", 0, 200), ("GET", 0, 500)])
def test_a_door_without_a_mover(method, size, status):
    """It accepts the connection, but it does nothing until there is a mover, or
    until it gives up."""
    mover = threading.Event()

    def door():
        connection, _ = server.accept()
        with connection:
            mover.wait(10)
            left = max(size, 1)
            while left > 0 and (data := connection.recv(1_000_000)):
                left -= len(data)
            connection.sendall(b"HTTP/1.1 %d X\r\nContent-Length: 0\r\n\r\n" % status)
    remote = AdaRemote(SimpleNamespace(_api=None), "/x")
    clock = remote.slots.movers.clock = Clock()
    remote.slots.movers.tick = 0
    answers = []

    def transfer():
        remote.slots.enter(4, lambda: False)
        answers.append(client.request(method, url, content=bytes(size)).status_code)
        remote.slots.leave()
    with socket.create_server(("127.0.0.1", 0)) as server, \
            httpx.Client(timeout=5, trust_env=False) as client:
        remote._wrap_transport(client)
        url = f"http://127.0.0.1:{server.getsockname()[1]}/f"
        threading.Thread(target=door, daemon=True).start()
        thread = threading.Thread(target=transfer, daemon=True)
        thread.start()
        time.sleep(0.5)
        clock.now += 20
        assert list(remote.slots.movers._waited().values()) == [20]
        mover.set()
        thread.join(10)
        assert answers == [status]
        assert remote.slots.groups[0].started == (status == 200)
