"""Breaking off connections, with real sockets."""

from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from dcache_sync.connections import hang_up
from dcache_sync.errors import Stopped
from dcache_sync.remote import AdaRemote


@pytest.fixture
def server():
    """Answers each request with the start of a file, and then nothing."""
    listener = socket.create_server(("127.0.0.1", 0))
    connections = []

    def serve():
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            connections.append(connection)
            connection.recv(10_000)
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\nstart")
    threading.Thread(target=serve, daemon=True).start()
    yield f"http://127.0.0.1:{listener.getsockname()[1]}/"
    listener.close()
    for connection in connections:
        connection.close()


@pytest.mark.parametrize("wrapped", [False, True])
def test_hang_up(server, wrapped):
    remote = AdaRemote(SimpleNamespace(_api=None), "/x")
    client = httpx.Client(timeout=30, trust_env=False)
    if wrapped:
        remote._wrap_transport(client)
    started, results = threading.Event(), []
    sockets = []

    def read():
        try:
            with client.stream("GET", server) as response:
                sockets.append(response.extensions["network_stream"].get_extra_info("socket"))
                for _ in response.iter_raw():
                    started.set()
        except httpx.TransportError as exc:
            results.append(exc)
    thread = threading.Thread(target=read)
    thread.start()
    assert started.wait(5)
    begin = time.monotonic()
    hang_up(client)
    thread.join(5)
    assert not thread.is_alive() and time.monotonic() - begin < 1
    assert results and sockets[0].fileno() == -1
    hang_up(client)                          # nothing to do any more
    client.close()


def test_nothing_new_starts_after_aborting(server):
    """Not even with a client that a thread had already."""
    remote = AdaRemote(SimpleNamespace(_api=None), "/x")
    client = httpx.Client(trust_env=False)
    remote._wrap_transport(client)
    remote._webdav = SimpleNamespace(_client=client, close=client.close)
    remote.abort_transfers()
    with pytest.raises(Stopped):
        client.get(server)
    assert not client.is_closed
    remote.allow_transfers()
    assert client.is_closed and remote._webdav is None


def test_another_version_of_httpx():
    closed = []
    hang_up(SimpleNamespace(close=lambda: closed.append(True)))
    assert closed
