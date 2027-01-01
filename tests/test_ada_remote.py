"""The Ada adapter, against a fake REST API that answers like dCache."""

from __future__ import annotations

import queue
from types import SimpleNamespace

import pytest

from dcache_sync.remote import AdaRemote, RemoteNotFound

ROOT = "/pnfs/example.org/data/homer/dcache-sync"


class FakeAPI:
    base_url = "https://dcache.example.org:3880/api/v1"

    def __init__(self, tree):
        self.tree = tree
        self.calls = []

    def get(self, endpoint, params=None):
        from ada.exceptions import AdaNotFoundError
        from urllib.parse import unquote

        self.calls.append((endpoint, params))
        path = unquote(endpoint[len("namespace/"):])
        if path not in self.tree:
            raise AdaNotFoundError(f"Not found: {path}")
        return self.tree[path]

    def get_absolute(self, url):
        return {"path": ROOT + "/sub"}


TREE = {
    ROOT: {
        "fileType": "DIR",
        "children": [
            {"fileName": "a.txt", "fileType": "REGULAR", "size": 3, "mtime": 1766000000000,
             "pnfsId": "0000AAAA", "fileLocality": "ONLINE",
             "checksums": [{"type": "ADLER32", "value": "024D0127"}]},
            {"fileName": "tape.tar", "fileType": "REGULAR", "size": 10, "pnfsId": "0000BBBB",
             "fileLocality": "NEARLINE", "checksums": [{"type": "MD5_TYPE", "value": "ab"}]},
            {"fileName": "both.tar", "fileType": "REGULAR", "size": 10, "pnfsId": "0000CCCC",
             "fileLocality": "ONLINE_AND_NEARLINE",
             "checksums": [{"type": "ADLER32", "value": "1"}]},
            {"fileName": "uploading.bin", "fileType": "REGULAR", "size": 0, "pnfsId": "0000DDDD",
             "fileLocality": "ONLINE"},
            {"fileName": "sub", "fileType": "DIR", "pnfsId": "0000EEEE"},
            {"fileName": "link", "fileType": "LINK"},
        ],
    },
    ROOT + "/sub": {"fileType": "DIR", "children": []},
}


@pytest.fixture
def remote():
    api = FakeAPI(TREE)
    client = SimpleNamespace(_api=api, close=lambda: None)
    return AdaRemote(client, ROOT)


def test_one_listing_call_per_directory_with_checksums_and_locality(remote):
    snap = remote.scan()
    calls = [c for c in remote.api.calls if c[1] and "children" in c[1]]
    assert len(calls) == 2  # root and sub, nothing per file
    assert calls[0][1] == {"children": "true", "checksum": "true", "locality": "true"}
    e = snap.entries
    assert e["a.txt"].checksums == {"adler32": "024d0127"}
    assert e["a.txt"].fileid == "0000AAAA" and e["a.txt"].mtime == 1766000000
    assert e["tape.tar"].online is False and e["tape.tar"].checksums == {"md5": "ab"}
    assert e["both.tar"].online is True
    assert e["sub"].is_dir
    assert "link" not in e
    assert "uploading.bin" in snap.unstable  # no checksum yet


def test_missing_root_is_an_error_not_an_empty_folder():
    api = FakeAPI({})
    remote = AdaRemote(SimpleNamespace(_api=api, close=lambda: None), ROOT)
    with pytest.raises(RuntimeError, match="does not exist"):
        remote.scan()
    with pytest.raises(RemoteNotFound):
        remote.list_dir("")


def test_event_from_ada_is_mapped_to_its_folder(tmp_path, remote):
    from dcache_sync.watch import FULL, RemoteEvents

    out = queue.Queue()
    ev = RemoteEvents(remote, tmp_path, out)
    url = f"{FakeAPI.base_url}/events/channels/ch1/subscriptions/inotify/sub42"
    # This is how Ada's EventService yields an inotify event today.
    ev._on_event({"event": {"name": "new.txt", "mask": ["IN_CREATE"]},
                  "id": "7", "subscription": url})
    assert out.get_nowait() == "sub"
    ev._on_event({"event": {"mask": ["IN_Q_OVERFLOW"]}, "subscription": url})
    assert out.get_nowait() == FULL


# ---- a WebDAV door that the user chose ----

def with_door(door, trusted=()):
    from ada.auth import TokenAuth

    class API(FakeAPI):
        auth, verify, trusted_doors = TokenAuth("secret"), True, trusted

        def get(self, endpoint, params=None, **_kwargs):
            if endpoint == "doors":
                return [{"protocol": "https", "addresses": ["webdav.example.org"], "port": 2880}]
            return super().get(endpoint, params)

        def get_absolute(self, url):
            return {}                        # config.js, without a door
    client = SimpleNamespace(_api=API(TREE), close=lambda: None,
                             auth=SimpleNamespace(validate=lambda: None),
                             whoami=lambda: {"username": "homer"})
    return AdaRemote(client, ROOT, door=door)


@pytest.mark.parametrize("door, trusted", [
    ("https://webdav.example.org:2880", ()),           # dCache names it
    ("https://dcache.example.org:2880", ()),           # the host of the API
    ("https://alias.example.org", ("alias.example.org",)),
])
def test_a_door_that_is_known(door, trusted):
    remote = with_door(door, trusted)
    assert remote.webdav().door == door
    remote._webdav.close()


@pytest.mark.parametrize("door, message", [
    ("https://webdav.example.com:2880", "doesn't name 'webdav.example.com'"),
    ("http://webdav.example.org:2880", "must start with 'https://'"),
    ("webdav.example.org:2880", "must start with 'https://'"),
])
def test_a_door_that_gets_no_token(door, message):
    from ada.exceptions import AdaAuthError

    from dcache_sync.errors import Kind, classify

    remote = with_door(door)
    with pytest.raises(AdaAuthError, match=message) as caught:
        remote.webdav()
    assert remote._webdav is None
    assert classify(caught.value) is Kind.AUTH         # stop, not one error for each file


def test_an_unknown_door_is_refused_when_setting_up():
    from ada.exceptions import AdaAuthError

    from dcache_sync import setup
    from dcache_sync.config import Config

    with pytest.raises(AdaAuthError, match="webdav.example.com"):
        setup.check_connection(Config(remote_root=ROOT),
                               lambda c: with_door("https://webdav.example.com"))
