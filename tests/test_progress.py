"""Progress messages during long transfers."""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import httpx

from dcache_sync.config import Config
from dcache_sync.progress import Progress, format_size, format_time
from dcache_sync.remote import AdaRemote
from dcache_sync.sync import Syncer

from fake_remote import FakeRemote

GB = 10**9


def make(files=None, size=0):
    now = [0.0]
    return Progress("Uploaded", 0, files, size, clock=lambda: now[0]), now


def test_line_counts_files_in_progress():
    p, now = make(files=1000, size=100 * GB)
    p.begin(20 * GB)
    p.add(20 * GB)
    p.end()
    p.begin(50 * GB)
    p.add(5 * GB)
    now[0] = 1000
    assert p.report() == ("Uploaded 1 of 1,000 files, 25.0 of 100.0 GB (25%), "
                          "25.0 MB/s, about 50 min left")
    now[0] = 1060                                   # nothing in the last minute
    assert "0.0 kB/s, about 53 min left" in p.report()


def test_data_sent_twice_and_failures_do_not_spoil_the_total():
    p, now = make(files=3, size=3 * GB)
    p.begin(GB)
    p.add(GB)
    p.add(GB)                                       # again, after a redirect
    now[0] = 10
    assert "1.0 of 3.0 GB" in p.report()
    p.end(ok=False)
    now[0] = 20
    assert "0 of 2 files, 0.0 of 2.0 GB (0%)" in p.report()
    assert "remaining time unknown" in p.report()


def test_each_thread_has_its_own_file():
    p, now = make(files=2, size=2 * GB)

    def work():
        p.begin(GB)
        p.add(GB // 2)
        ready.wait(5)
        ready.wait(5)
        p.end()
    ready = threading.Barrier(3)
    threads = [threading.Thread(target=work) for _ in range(2)]
    [t.start() for t in threads]
    ready.wait(5)
    now[0] = 10
    assert "0 of 2 files, 1.0 of 2.0 GB" in p.report()
    ready.wait(5)
    [t.join() for t in threads]
    assert "2 of 2 files, 2.0 of 2.0 GB (100%)" in p.report()


def test_formats():
    assert format_size(1500) == "1.5 kB" and format_size(2.5e12) == "2.5 TB"
    assert format_time(20) == "less than a minute"
    assert format_time(40000) == "about 11 h 7 min" and format_time(200000) == "about 2 days 7 h"


def test_line_that_counts_actions():
    now = [0.0]
    p = Progress("Deleted", 0, 4195, 4195, clock=lambda: now[0], things="files in dCache")
    for _ in range(1000):
        p.begin(1)
        p.end()
    now[0] = 50
    assert p.report() == "Deleted 1,000 of 4,195 files in dCache (24%), about 3 min left"


def test_more_lines_in_the_first_minute():
    p, waits = Progress("Uploaded", 60, 1, 1), []

    class Stop:
        def wait(self, seconds):
            waits.append(seconds)
            return len(waits) == 9
    p._stop = Stop()
    p._run()
    assert waits == [10] * 6 + [60] * 3


def test_sync_logs_progress(tmp_path, caplog):
    class Slow(FakeRemote):
        def put(self, local_path, rel):
            time.sleep(0.03)
            super().put(local_path, rel)

    cfg = Config(remote_root="/x", settle_time=0, transfers=2, progress_interval=0.02)
    cfg.save(tmp_path)
    for i in range(8):
        (tmp_path / f"{i}.txt").write_text("x" * 1000)
    time.sleep(0.01)
    with caplog.at_level(logging.INFO, "dcache_sync.progress"):
        s = Syncer(tmp_path, cfg, Slow())
        assert not s.round().report.errors
    lines = [r.getMessage() for r in caplog.records if r.name == "dcache_sync.progress"]
    assert any(x.startswith("Uploaded") and "of 8 files" in x for x in lines)
    assert not [t for t in threading.enumerate() if t.name == "dcache-sync-progress"]


def test_bytes_are_counted_while_transferring(tmp_path):
    received = []

    def server(request):
        if request.method == "PUT":
            received.append((request.read(), request.headers.get("content-length")))
            return httpx.Response(201, text="created")
        return httpx.Response(200, content=iter([b"d" * 2500] * 2))

    remote = AdaRemote(SimpleNamespace(_api=None), "/x")
    client = httpx.Client(transport=httpx.MockTransport(server))
    remote._wrap_transport(client)
    counted = []
    remote.on_transfer = counted.append
    f = tmp_path / "f"
    f.write_bytes(b"u" * 200_000)
    with open(f, "rb") as handle:
        assert client.put("https://door/x", content=handle).status_code == 201
    assert received == [(b"u" * 200_000, "200000")]
    assert sum(counted) == 200_000 and len(counted) > 1
    counted.clear()
    assert client.get("https://door/x").content == b"d" * 5000
    assert sum(counted) == 5000
    client.close()
