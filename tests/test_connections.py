"""Breaking off connections, with real sockets."""

from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from dcache_sync.connections import _sockets, hang_up, notice_dead
from dcache_sync.errors import Kind, Stopped, classify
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


@pytest.mark.skipif(not hasattr(socket, "TCP_USER_TIMEOUT"), reason="only on Linux")
def test_a_dead_connection_is_given_up():
    """Really cutting off a connection needs root. But the system has the same
    time limit for a server that doesn't take the data, and that we can do."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        with httpx.Client(timeout=30) as client:
            notice_dead(client, 1)
            start = time.monotonic()
            with pytest.raises(httpx.TransportError) as info:
                client.put(f"http://127.0.0.1:{listener.getsockname()[1]}/",
                           content=bytes(20_000_000))
    assert time.monotonic() - start < 20 and classify(info.value) is Kind.OFFLINE


@pytest.mark.skipif(not hasattr(socket, "TCP_USER_TIMEOUT"), reason="only on Linux")
@pytest.mark.parametrize("wrap, seconds", [
    (lambda client: AdaRemote(SimpleNamespace(_api=None), "/x")._wrap_transport(client), 240),
    (AdaRemote._limit_waiting, 150),
])
def test_dead_connections_are_noticed(server, wrap, seconds):
    """For transfers, and for the REST API with its events."""
    with httpx.Client() as client:
        wrap(client)
        with client.stream("GET", server):
            found, = _sockets(client)
            assert found.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
            assert [found.getsockopt(socket.IPPROTO_TCP, option) for option in (
                socket.TCP_KEEPIDLE, socket.TCP_KEEPINTVL, socket.TCP_USER_TIMEOUT)
            ] == [60, 15, seconds * 1000]
