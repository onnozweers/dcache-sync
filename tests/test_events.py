"""dCache event channels, against a fake that answers like dCache 'master'
did in December 2026."""

from __future__ import annotations

import logging
import queue
import threading
from types import SimpleNamespace

import httpx
import pytest
from ada.exceptions import AdaAuthenticationError, AdaNotFoundError

from dcache_sync.remote import AdaRemote
from dcache_sync.watch import FULL, RemoteEvents

ROOT = "/pnfs/example.org/data/homer/box"


class FakeEventsAPI:
    base_url = "https://dcache.example.org:3880/api/v1"

    def __init__(self):
        self.channels = {}        # channel id -> {subscription id: path}
        self.missing = set()      # paths that don't exist
        self.streams = []         # scripted results of successive stream_sse calls
        self.lookups = 0          # number of "which path is this?" requests
        self.stream_ids = []      # last_event_id of each stream_sse call

    def post_raw(self, endpoint, json=None):
        if endpoint != "events/channels":
            return self._post_subscription(endpoint, json)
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

    def _post_subscription(self, endpoint, json):
        path = json["path"]
        assert isinstance(json["flags"], list) and "IN_OPEN" not in json["flags"]
        if endpoint.split("/")[2] not in self.channels or path in self.missing:
            return httpx.Response(404)
        cid, subs = self._subs(endpoint)
        sub_id = f"id{path.replace('/', '_')}"
        if sub_id in subs:
            return httpx.Response(409)
        subs[sub_id] = path
        return httpx.Response(201, headers={"Location": f"{self.base_url}/{endpoint}/{sub_id}"})

    def _handle_response(self, response):
        raise AdaNotFoundError("Not found") if response.status_code == 404 else RuntimeError()

    def get(self, endpoint, params=None):
        cid, subs = self._subs(endpoint)
        return [f"{self.base_url}/events/channels/{cid}/subscriptions/inotify/{s}" for s in subs]

    def get_absolute(self, url):
        self.lookups += 1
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


def make_events(api, tmp_path, listen=False):
    remote = AdaRemote(SimpleNamespace(_api=api), ROOT)
    ev = RemoteEvents(remote, tmp_path, queue.Queue())
    if not listen:
        ev.start = lambda: None              # the test calls run(), or doesn't need it
    return ev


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
    assert set(ev.sub_paths.values()) == {"", "sub"}
    assert api.lookups == 0               # the Location header tells it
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
    ev.start_channel({"", "sub"})
    drain(ev.out)

    def stop():
        ev.stop()
        yield {"event": "SYSTEM", "data": "{}"}

    api.channels = {"dummy": {}}          # chan1 expired
    api.streams = [stop]
    ev.run()
    assert ev.channel_id == "chan2" and len(api.stream_ids) == 2     # it listens at once
    assert drain(ev.out) == [FULL]        # after that round, the watcher does this:
    ev.stop_event.clear()
    ev.ensure({"", "sub"})
    assert set(api.channels["chan2"].values()) == {ROOT, ROOT + "/sub"}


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


def test_reading_a_folder_is_not_a_change(api, tmp_path):
    """Our own listings cause these; reacting would be an endless loop."""
    ev = make_events(api, tmp_path)
    ev.start_channel({""})
    drain(ev.out)
    [sub] = api.get("events/channels/chan1/subscriptions")
    for mask in (["IN_OPEN", "IN_ISDIR"], ["IN_CLOSE_NOWRITE", "IN_ISDIR"], ["IN_ACCESS"]):
        ev._on_event({"event": {"name": "sub", "mask": mask}, "subscription": sub})
    assert drain(ev.out) == []
    ev._on_event({"event": {"name": "f", "mask": ["IN_MOVED_TO"]}, "subscription": sub})
    assert drain(ev.out) == [""]


def test_new_folder_is_listed_again_after_subscribing(api, tmp_path):
    ev = make_events(api, tmp_path)
    ev.start_channel({""})
    drain(ev.out)
    api.missing.add(ROOT + "/gone")
    ev.ensure({"", "new", "gone"})        # 'gone' vanished: not an error
    assert drain(ev.out) == ["new"]
    ev.ensure({""})
    assert set(api.channels["chan1"].values()) == {ROOT}


class Impatient(FakeEventsAPI):
    """Closes a channel at once if nobody listens when it is used."""

    def __init__(self):
        super().__init__()
        self.listening, self.done = threading.Event(), threading.Event()

    def _check(self, cid):
        if not self.listening.wait(2):
            self.channels.pop(cid, None)

    def _post_subscription(self, endpoint, json):
        self._check(endpoint.split("/")[2])
        return super()._post_subscription(endpoint, json)

    def get_absolute(self, url):
        self._check(url[len(self.base_url) + 1:].split("/")[2])
        return super().get_absolute(url)

    def stream_sse(self, endpoint, last_event_id=None, timeout=0):
        self._subs(endpoint)
        self.listening.set()
        self.done.wait(10)
        self.listening.clear()
        yield {"event": "SYSTEM", "data": "{}"}


def test_listen_before_subscribing(tmp_path):
    """Subscribing to many folders takes longer than a channel lives without a listener."""
    api = Impatient()
    for _ in range(2):                    # the second time, the channel exists
        ev = make_events(api, tmp_path, listen=True)
        try:
            ev.start_channel({"", "a", "b"})
            assert ev.is_alive() and list(api.channels) == ["chan1"]
            assert set(ev.sub_paths.values()) == {"", "a", "b"}
        finally:
            ev.stop_event.set()
            api.done.set()
            ev.join(5)
        assert not ev.is_alive()
        api.done.clear()


def test_a_folder_is_known_as_soon_as_it_is_subscribed(api, tmp_path):
    ev = make_events(api, tmp_path)
    known, real = [], ev._subscribe

    def subscribe(rel):
        known.append(set(ev.sub_paths.values()))
        return real(rel)
    ev._subscribe, ev.remote.concurrency = subscribe, 1
    ev.start_channel({"", "a"})
    assert known == [set(), {""}]


@pytest.mark.parametrize("error, text", [
    (AdaAuthenticationError("Check that the token is valid"), "refused the login"),
    (ConnectionError("cable"), "interrupted (cable)"),
])
def test_what_is_said_when_the_stream_breaks(api, tmp_path, caplog, error, text):
    ev = make_events(api, tmp_path)
    ev.start_channel({""})
    drain(ev.out)
    ev.stop_event.wait = lambda seconds: ev.stop_event.set()
    api.streams = [error]
    with caplog.at_level(logging.INFO, "dcache_sync"):
        ev.run()
    [message] = [r.getMessage() for r in caplog.records]
    assert text in message and "Check that" not in message
    assert drain(ev.out) == [FULL]        # and that round gets a new token
