"""dCache event channels, against a fake that answers like dCache 'master'
did in December 2026."""

from __future__ import annotations

import queue
from types import SimpleNamespace

import httpx
import pytest
from ada.exceptions import AdaNotFoundError

from dcache_sync.remote import AdaRemote
from dcache_sync.watch import FULL, RemoteEvents

ROOT = "/pnfs/example.org/data/alice/box"


class FakeEventsAPI:
    base_url = "https://dcache.example.org:3880/api/v1"

    def __init__(self):
        self.channels = {}        # channel id -> {subscription id: path}
        self.missing = set()      # paths that don't exist
        self.streams = []         # scripted results of successive stream_sse calls
        self.stream_ids = []      # last_event_id of each stream_sse call

    def post_raw(self, endpoint, json=None):
        assert endpoint == "events/channels"
        cid = f"chan{len(self.channels) + 1}"
        self.channels[cid] = {}
        # dCache: empty body, URL in the Location header
        return httpx.Response(
            201, headers={"Location": f"{self.base_url}/events/channels/{cid}"})

    def _subs(self, endpoint):
        cid = endpoint.split("/")[2]
        if not self.channels.get(cid) and cid not in self.channels:
            raise AdaNotFoundError("No such channel")
        return cid, self.channels[cid]

    def post(self, endpoint, json=None):
        cid, subs = self._subs(endpoint)
        if json["path"] in self.missing:
            raise AdaNotFoundError("No such path")
        subs[f"id{json['path'].replace('/', '_')}"] = json["path"]

    def get(self, endpoint, params=None):
        cid, subs = self._subs(endpoint)
        return [f"{self.base_url}/events/channels/{cid}/subscriptions/inotify/{s}" for s in subs]

    def get_absolute(self, url):
        cid, subs = self._subs(url[len(self.base_url) + 1:])
        return {"path": subs[url.rsplit("/", 1)[-1]]}

    def delete(self, endpoint):
        cid, subs = self._subs(endpoint)
        del subs[endpoint.rsplit("/", 1)[-1]]

    def stream_sse(self, endpoint, last_event_id=None, timeout=0):
        self.stream_ids.append(last_event_id)
        self._subs(endpoint)
        step = self.streams.pop(0)
        if isinstance(step, Exception):
            raise step
        yield from step()


@pytest.fixture
def api():
    return FakeEventsAPI()


def make_events(api, tmp_path):
    remote = AdaRemote(SimpleNamespace(_api=api), ROOT)
    return RemoteEvents(remote, tmp_path, queue.Queue())


def drain(q):
    items = []
    while not q.empty():
        items.append(q.get_nowait())
    return items


def test_channel_id_comes_from_location_header(api, tmp_path):
    ev = make_events(api, tmp_path)
    ev.start_channel({"", "sub"})
    assert ev.channel_id == "chan1"
    assert set(api.channels["chan1"].values()) == {ROOT, ROOT + "/sub"}
    # Whatever changed between the scan and the subscriptions is picked up.
    assert FULL in drain(ev.out)


def test_live_channel_is_reused_and_expired_one_replaced(api, tmp_path):
    make_events(api, tmp_path).start_channel({""})
    ev = make_events(api, tmp_path)
    ev.start_channel({"", "sub"})
    assert ev.channel_id == "chan1" and len(api.channels) == 1

    del api.channels["chan1"]
    api.channels["other"] = {}
    ev = make_events(api, tmp_path)
    ev.start_channel({""})
    assert ev.channel_id == "chan2"
    # The expired ID is forgotten, so the next start finds the live one.
    assert ev.service._state.find_channel_id_by_name(ev.channel_name) == "chan2"


def test_expired_channel_is_replaced_while_streaming(api, tmp_path):
    ev = make_events(api, tmp_path)
    ev.start_channel({"", "sub", "gone"})
    drain(ev.out)
    api.missing.add(ROOT + "/gone")

    def stop():
        ev.stop()
        yield {"event": "SYSTEM", "data": "{}"}

    api.channels = {"dummy": {}}          # chan1 expired
    api.streams = [stop]
    ev.run()
    assert ev.channel_id == "chan2"
    assert set(api.channels["chan2"].values()) == {ROOT, ROOT + "/sub"}
    assert FULL in drain(ev.out)


def test_quiet_stream_resumes_without_full_scan(api, tmp_path):
    ev = make_events(api, tmp_path)
    ev.start_channel({""})
    drain(ev.out)
    [sub] = api.get("events/channels/chan1/subscriptions")

    def one_event():
        yield {"event": "inotify", "id": "7", "data":
               '{"event": {"name": "a", "mask": ["IN_CREATE"]}, "subscription": "%s"}' % sub}
        raise httpx.ReadTimeout("quiet")

    def stop():
        ev.stop()
        yield {"event": "SYSTEM", "data": "{}"}

    api.streams = [one_event, stop]
    ev.run()
    assert api.stream_ids == [None, "7"]
    assert drain(ev.out) == [""]          # just the changed folder


def test_new_folder_is_listed_again_after_subscribing(api, tmp_path):
    ev = make_events(api, tmp_path)
    ev.start_channel({""})
    drain(ev.out)
    api.missing.add(ROOT + "/gone")
    ev.ensure({"", "new", "gone"})        # 'gone' vanished: not an error
    assert drain(ev.out) == ["new"]
    ev.ensure({""})
    assert set(api.channels["chan1"].values()) == {ROOT}
