"""The speed limits."""

from __future__ import annotations

import http.server
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from dcache_sync.errors import Stopped
from dcache_sync.limiter import SLOWEST, Limiter, Limits
from dcache_sync.remote import AdaRemote


def in_threads(count, work):
    threads = [threading.Thread(target=work) for _ in range(count)]
    begin = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return time.monotonic() - begin


@pytest.mark.parametrize("threads", [1, 4])
def test_threads_share_the_limit(threads):
    limiter = Limiter(1_000_000)

    def work():
        for _ in range(800_000 // 20_000 // threads):
            limiter.wait(20_000)
    # 0.8 s, of which 0.25 s may be caught up.
    assert 0.5 < in_threads(threads, work) < 1.5


def test_no_credit_after_a_pause():
    limiter = Limiter(1_000_000)
    time.sleep(0.6)
    begin = time.monotonic()
    limiter.wait(500_000)
    assert time.monotonic() - begin > 0.2


def test_no_limit_and_the_slowest():
    limiter = Limiter()
    begin = time.monotonic()
    limiter.wait(10**12)
    assert time.monotonic() - begin < 0.1 and limiter.piece == 65536
    limiter.set(1)
    assert limiter._rate == SLOWEST and limiter.piece == 4096


@pytest.mark.parametrize("rate", [0, 100_000_000])
def test_change_while_waiting(rate):
    limiter = Limiter(SLOWEST)
    threading.Timer(0.2, limiter.set, [rate]).start()
    assert in_threads(3, lambda: limiter.wait(1_000_000)) < 2    # it would be 300 s


def test_stop_while_waiting():
    limiter, stopped = Limiter(SLOWEST), threading.Event()
    threading.Timer(0.2, stopped.set).start()

    def check():
        if stopped.is_set():
            raise Stopped()
    begin = time.monotonic()
    with pytest.raises(Stopped):
        limiter.wait(1_000_000, check)
    assert time.monotonic() - begin < 2


@pytest.fixture
def server():
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_PUT(self):
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(DATA)))
            self.end_headers()
            self.wfile.write(DATA)

        def log_message(self, *args):
            pass
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}/f", received
    s.shutdown()
    s.server_close()


DATA = bytes(range(256)) * 4000              # about 1 MB


@pytest.mark.parametrize("method", ["PUT", "GET"])
def test_transfers(server, tmp_path, method):
    """Each direction has its own limit, and the data stays the same."""
    url, received = server
    path = tmp_path / "f"
    path.write_bytes(DATA)

    def transfer(up, down):
        remote = AdaRemote(SimpleNamespace(_api=None), "/x", limits=Limits(up, down))
        counted = []
        remote.on_transfer = counted.append
        with httpx.Client(trust_env=False) as client:
            remote._wrap_transport(client)
            begin = time.monotonic()
            if method == "PUT":
                with path.open("rb") as handle:
                    client.put(url, content=handle)
                assert received.pop() == DATA
            else:
                assert client.get(url).content == DATA
            assert sum(counted) == len(DATA)
            return time.monotonic() - begin
    limits = (1500, 0) if method == "PUT" else (0, 1500)
    assert 0.35 < transfer(*limits) < 2
    assert transfer(*reversed(limits)) < 0.35
