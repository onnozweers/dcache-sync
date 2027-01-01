"""Downloads that continue where they were."""

from __future__ import annotations

import http.server
import os
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from ada.exceptions import AdaAPIError
from ada.webdav import WebdavClient

from dcache_sync import localfs
from dcache_sync.config import Config
from dcache_sync.progress import Progress
from dcache_sync.remote import AdaRemote
from dcache_sync.sync import Syncer

from fake_remote import FakeRemote

DATA = bytes(range(256)) * 400


class Remote(FakeRemote):
    """Its downloads break halfway, as long as there are ``breaks``."""

    def __init__(self):
        super().__init__()
        self.breaks, self.starts, self.error = 0, [], ConnectionError("gone")

    def get(self, rel, local_path):
        data = self.files[rel]["data"]
        with open(local_path, "ab") as out:
            start = out.tell()
            self.starts.append(start)
            if self.breaks:
                self.breaks -= 1
                out.write(data[start:start + 1000])
                raise self.error
            out.write(data[start:])


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(localfs, "RESUME_SIZE", 5000)
    root = tmp_path / "box"
    root.mkdir()
    config = Config("/x", settle_time=0)
    config.save(root)
    syncer = Syncer(root, config, Remote())
    syncer.retry_delays = ()
    yield syncer
    syncer.close()


def parts(box):
    return [p.stat().st_size for p in (box.root / ".dcache-sync" / "tmp").glob("*")]


def test_continue_in_the_next_rounds(box):
    box.remote.write("big", DATA)
    box.remote.breaks = 2
    assert box.round().report.errors and parts(box) == [1000]
    assert box.round().report.errors and parts(box) == [2000]
    assert not box.round().report.errors
    assert box.remote.starts == [0, 1000, 2000]
    assert (box.root / "big").read_bytes() == DATA and not parts(box)


def test_continue_with_the_next_try_in_a_round(box):
    box.retry_delays = (0.01,)
    box.remote.write("big", DATA)
    box.remote.breaks = 1
    assert not box.round().report.errors and box.remote.starts == [0, 1000]


def test_small_files_start_again(box):
    box.remote.write("small", b"x" * 4000)
    box.remote.breaks = 1
    assert box.round().report.errors and not parts(box)
    assert not box.round().report.errors and box.remote.starts == [0, 0]


def test_another_file_by_now(box):
    box.remote.write("big", DATA)
    box.remote.breaks = 1
    box.round()
    del box.remote.files["big"]
    box.remote.write("big", DATA[::-1])                    # gets another ID
    assert not box.round().report.errors
    assert box.remote.starts == [0, 0] and (box.root / "big").read_bytes() == DATA[::-1]
    assert not parts(box)


def test_the_first_part_is_wrong(box):
    """For instance after a power failure."""
    box.remote.write("big", DATA)
    box.remote.breaks = 1
    box.round()
    part, = (box.root / ".dcache-sync" / "tmp").glob("*")
    part.write_bytes(b"\0" * 1000)
    errors = box.round().report.errors
    assert "checksum" in errors[0][1] and not parts(box) and not (box.root / "big").exists()
    assert not box.round().report.errors and (box.root / "big").read_bytes() == DATA


@pytest.mark.parametrize("size, starts", [(len(DATA), [0]), (len(DATA) + 5, [0, 0])])
def test_everything_is_here_or_too_much(box, size, starts):
    box.remote.write("big", DATA)
    box.remote.breaks = 1
    box.round()
    part, = (box.root / ".dcache-sync" / "tmp").glob("*")
    part.write_bytes((DATA + b"12345")[:size])
    assert not box.round().report.errors
    assert box.remote.starts == starts and (box.root / "big").read_bytes() == DATA


def test_not_kept_when_the_disk_is_full(box):
    box.remote.write("big", DATA)
    box.remote.breaks, box.remote.error = 1, OSError(28, "No space left on device")
    with pytest.raises(Exception):
        box.round()
    assert not parts(box)


def test_not_wanted_any_more(box):
    box.remote.write("big", DATA)
    box.remote.breaks = 1
    box.round()
    del box.remote.files["big"]
    box.round()
    assert not parts(box)


def test_progress_after_skipping():
    now = [0.0]
    p = Progress("Downloaded", 0, 1, 1000, clock=lambda: now[0], kind="download")
    p.begin(1000)
    p.skip(800)
    now[0] = 10
    p.add(100)
    info = p.info()
    assert info.size == 900 and info.speed == 10 and info.fraction > 0
    p.end()
    assert p.size == 1000


# ---- with Ada, over HTTP ----

@pytest.fixture
def door():
    """A WebDAV door that redirects to a pool, like dCache."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        ranges, pause = True, 0

        def do_GET(self):
            wanted = self.headers.get("Range")
            seen.append((self.path, wanted, self.headers.get("Authorization")))
            if self.path.startswith("/x/"):
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{port}/pool{self.path}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            time.sleep(self.pause)
            start = int(wanted[6:-1]) if wanted and self.ranges else 0
            if start >= len(DATA):
                self.send_error(416)
                return
            self.send_response(206 if start else 200)
            if start:
                self.send_header("Content-Range", f"bytes {start}-{len(DATA) - 1}/{len(DATA)}")
            self.send_header("Content-Length", str(len(DATA) - start))
            self.end_headers()
            self.wfile.write(DATA[start:])

        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    auth = SimpleNamespace(headers=lambda: {"Authorization": "secret"},
                           get_httpx_auth=lambda url=None: None, get_client_cert=lambda: None)
    remote = AdaRemote(SimpleNamespace(_api=None), "/x")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("ada.webdav.build_ssl_kwargs", lambda auth, verify: {})
        remote._webdav = WebdavClient(f"http://127.0.0.1:{port}", auth,
                                      allow_insecure_redirects=True)
    remote._wrap_transport(remote._webdav._client)
    yield SimpleNamespace(remote=remote, seen=seen, handler=Handler)
    remote._webdav.close()
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("ranges", [True, False])
def test_only_the_rest_is_received(door, tmp_path, ranges):
    door.handler.ranges = ranges
    file, received, resumed = tmp_path / "f", [], []
    file.write_bytes(DATA[:100_000])
    door.remote.on_transfer, door.remote.on_resume = received.append, resumed.append
    door.remote.get("f", str(file))
    assert file.read_bytes() == DATA
    assert sum(received) == (len(DATA) - 100_000 if ranges else len(DATA))
    assert resumed == ([100_000] if ranges else [])
    # Our credentials are not for the pool.
    assert door.seen == [("/x/f", "bytes=100000-", "secret"),
                         ("/pool/x/f", "bytes=100000-", None)]


def test_a_whole_file(door, tmp_path):
    door.remote.get("f", str(tmp_path / "f"))
    assert (tmp_path / "f").read_bytes() == DATA and door.seen[0][1] is None


@pytest.mark.parametrize("modified, sent", [(1577880000.7, "1577880000"), (0, None)])
def test_an_upload_keeps_the_time_of_the_file(door, tmp_path, monkeypatch, modified, sent):
    seen = []

    def answer(request):
        seen.append(request.headers.get("X-OC-Mtime"))
        return httpx.Response(201)
    file = tmp_path / "f"
    file.write_bytes(b"photo")
    os.utime(file, (modified, modified))
    monkeypatch.setattr(door.remote._webdav._client, "_transport", httpx.MockTransport(answer))
    door.remote.put(str(file), "f")
    assert seen == [sent]


@pytest.mark.parametrize("method", ["upload", "download"])
def test_no_advice_about_ada_cli_when_the_connection_fails(door, tmp_path, monkeypatch, method):
    def lost(request):
        raise httpx.ReadError("connection reset")
    (tmp_path / "f").write_bytes(b"")
    monkeypatch.setattr(door.remote._webdav._client, "_transport", httpx.MockTransport(lost))
    with pytest.raises(httpx.ReadError, match="^connection reset$"):
        if method == "upload":
            door.remote.put(str(tmp_path / "f"), "f")
        else:
            door.remote.get("f", str(tmp_path / "f"))


def test_there_is_no_such_part(door, tmp_path):
    (tmp_path / "f").write_bytes(DATA + b"more")
    with pytest.raises(AdaAPIError) as info:
        door.remote.get("f", str(tmp_path / "f"))
    assert info.value.status_code == 416


def test_no_advice_from_ada_while_a_transfer_waits(door, tmp_path, monkeypatch, caplog):
    """It mentions Ada's time limits, not ours, and we tell about a queue ourselves."""
    monkeypatch.setattr("ada.webdav.STALL_NOTICE_DELAY", 0.05, raising=False)
    door.handler.pause = 0.3
    door.remote.get("f", str(tmp_path / "f"))
    assert (tmp_path / "f").read_bytes() == DATA
    assert not [r for r in caplog.records if r.name.startswith("ada")]
