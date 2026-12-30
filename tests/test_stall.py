"""Transfers that hang, and what a failed upload leaves behind."""

from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from dcache_sync.remote import AdaRemote

from fake_remote import FakeRemote


@pytest.fixture
def silent_server():
    """Accepts connections and reads everything, but never answers a PUT; a
    GET gets half of the file."""
    server = socket.create_server(("127.0.0.1", 0))
    connections = []

    def serve(conn):
        try:
            if conn.recv(100_000).startswith(b"GET"):
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n" + b"x" * 500)
            while conn.recv(100_000):
                pass
        except OSError:
            pass

    def accept():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            connections.append(conn)
            threading.Thread(target=serve, args=(conn,), daemon=True).start()
    threading.Thread(target=accept, daemon=True).start()
    yield f"http://127.0.0.1:{server.getsockname()[1]}"
    server.close()
    for c in connections:
        c.close()


def wrapped_client(stall_timeout, **kwargs):
    client = httpx.Client(timeout=httpx.Timeout(30.0, read=None), **kwargs)  # as in Ada
    remote = AdaRemote(SimpleNamespace(_api=None), "/x", stall_timeout=stall_timeout)
    remote._wrap_transport(client)
    return client


@pytest.mark.parametrize("method", ["PUT", "GET"])
def test_a_transfer_that_hangs_is_broken_off(silent_server, method):
    with wrapped_client(0.3) as client:
        start = time.monotonic()
        with pytest.raises(httpx.ReadTimeout):
            client.request(method, silent_server + "/f",
                           content=b"data" if method == "PUT" else None)
        assert 0.2 < time.monotonic() - start < 5


def test_a_download_that_stops_halfway(silent_server, monkeypatch):
    """As after the computer has slept: the connection looks alive, but it's dead."""
    monkeypatch.setattr("dcache_sync.remote.FLOW_TIME", 0.3)
    received = []
    with wrapped_client(900) as client:
        start = time.monotonic()
        with pytest.raises(httpx.ReadTimeout):
            with client.stream("GET", silent_server + "/f") as response:
                for chunk in response.iter_bytes():
                    received.append(chunk)
        assert time.monotonic() - start < 5 and len(b"".join(received)) == 500


def test_large_uploads_get_more_time():
    seen = []

    def server(request):
        seen.append(dict(request.extensions["timeout"]))
        return httpx.Response(201)
    client = wrapped_client(900, transport=httpx.MockTransport(server))
    client.put("http://door/f", content=iter([b""]),
               headers={"Content-Length": str(500 * 10**9)})
    client.get("http://door/f")
    assert seen[0]["read"] == 900 + 10_000 and seen[1]["read"] == 900
    assert seen[0]["connect"] == 30             # the other limits are Ada's


def test_an_upload_may_wait_for_a_mover():
    """dCache's door doesn't read the data while the pool has no mover for it."""
    size = 20_000_000                           # more than fits in the buffers

    def door():
        connection, _ = server.accept()
        with connection:
            time.sleep(1)
            left = size
            while left > 0 and (data := connection.recv(1_000_000)):
                left -= len(data)
            connection.sendall(b"HTTP/1.1 201 Created\r\nContent-Length: 0\r\n\r\n")
    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(target=door, daemon=True).start()
        with httpx.Client(timeout=httpx.Timeout(5, write=0.2)) as client:
            AdaRemote(SimpleNamespace(_api=None), "/x")._wrap_transport(client)
            url = f"http://127.0.0.1:{server.getsockname()[1]}/f"
            assert client.put(url, content=bytes(size)).status_code == 201


@pytest.mark.parametrize("left_behind", [True, False])
def test_failed_upload_is_removed(tmp_path, left_behind):
    class Failing(FakeRemote):
        def put(self, local_path, rel):
            if left_behind:
                super().put(local_path, rel)
            raise ConnectionError("no answer")

    (tmp_path / "f").write_bytes(b"data")
    remote = Failing()
    with pytest.raises(ConnectionError):
        remote.put_atomic(str(tmp_path / "f"), "f")
    assert not remote.files


def test_temporary_files_do_not_go_to_the_trash_folder():
    deleted = []
    api = SimpleNamespace(delete=deleted.append)
    remote = AdaRemote(SimpleNamespace(_api=api), "/x", trash="/trash")
    remote.discard(".dcache-sync-up-1-f")
    assert deleted == ["namespace/%2Fx%2F.dcache-sync-up-1-f"]


def test_a_proxy_does_not_bypass_the_time_limit(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    client = wrapped_client(900)
    transport = client._transport_for_url(httpx.URL("https://door/f"))
    assert transport is not client._transport and type(transport) is type(client._transport)
