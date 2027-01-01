"""dCache is busy: an answer may get lost, or come late."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest
from ada.api import DcacheAPI
from ada.exceptions import AdaAPIAddressError, AdaAPIError
from ada.services.namespace import NamespaceService

from dcache_sync import remote as remote_module
from dcache_sync.errors import Kind, classify
from dcache_sync.remote import CHANGE_TIME, SMALL_TIME, AdaRemote

from test_trash import Namespace

LOST = httpx.ReadTimeout("The read operation timed out")


class Busy(Namespace):
    """Loses the answers to some requests, with or without carrying them out."""

    def __init__(self, *files):
        super().__init__(*files)
        self.lose = []                       # (method, part of the path, carry out, error)
        self.asked = []

    def _maybe(self, method, endpoint, call):
        self.asked.append((method, self._path(endpoint)))
        for rule in self.lose:
            if rule[0] == method and rule[1] in self._path(endpoint):
                self.lose.remove(rule)
                if rule[2]:
                    call()
                raise rule[3]
        return call()

    def get(self, endpoint, params=None, timeout=None):
        return self._maybe("GET", endpoint, lambda: super(Busy, self).get(endpoint, params))

    def post(self, endpoint, json):
        return self._maybe("POST", endpoint, lambda: super(Busy, self).post(endpoint, json))

    def delete(self, endpoint):
        return self._maybe("DELETE", endpoint, lambda: super(Busy, self).delete(endpoint))


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(remote_module, "TRY_AGAIN", 0)


def make(*files, trash=None):
    api = Busy(*files)
    client = SimpleNamespace(_api=api, namespace=NamespaceService(api), close=lambda: None)
    return api, AdaRemote(client, "/box", trash=trash)


@pytest.mark.parametrize("error", [LOST, AdaAPIError("busy", 503), AdaAPIError("timeout", 500)])
def test_ask_again(error):
    api, remote = make("/box/a")
    api.lose = [("GET", "/box/a", False, error)] * 2
    assert remote.stat("a").path == "a"
    api.lose = [("GET", "/box/a", False, error)] * 3
    with pytest.raises(type(error)):
        remote.stat("a")


@pytest.mark.parametrize("carried_out", [True, False])
def test_the_answer_to_a_change_is_lost(carried_out):
    api, remote = make("/box/a", "/box/c", "/box/e", trash="/t")
    api.lose = [("POST", "/box/a", carried_out, LOST), ("POST", "/box/c", carried_out, LOST),
                ("DELETE", "/box/e", carried_out, LOST), ("POST", "/box", carried_out, LOST)]
    remote.move("a", "b")
    remote.delete("c")                       # to the trash
    remote.discard("e")
    remote.mkdir("d")
    assert not api.lose and api.files[0] == "/box/b"
    assert len(api.files) == 2 and api.files[1].startswith("/t/") and "/box/d" in api.paths


def test_the_answer_to_the_check_is_lost_too():
    api, remote = make("/box/a")
    # Each GET is for one check: does "a" still exist?
    api.lose = [("POST", "/box/a", True, LOST), ("GET", "/box/a", False, LOST),
                ("GET", "/box/a", False, LOST)]
    remote.move("a", "b")
    assert api.files == ["/box/b"] and not api.lose
    # Ada takes a lost answer for "not found", and then the folder exists already.
    api.lose = [("GET", "/box/d", False, LOST), ("POST", "/box", True, LOST),
                ("GET", "/box/d", False, LOST)]
    remote.mkdir("d")
    assert "/box/d" in api.paths and not api.lose


def test_errors_that_are_no_reason_to_ask_again():
    api, remote = make("/box/a")
    api.lose = [("DELETE", "/box/a", False, AdaAPIError("denied", 403))]
    with pytest.raises(AdaAPIError):
        remote.discard("a")
    assert [m for m, _ in api.asked].count("DELETE") == 1


def test_do_not_ask_again_if_dcache_is_gone_or_the_user_wants_to_stop():
    api, remote = make("/box/a")
    api.lose = [("DELETE", "/box/a", False, LOST), ("GET", "/box", False, LOST)]
    with pytest.raises(httpx.ReadTimeout):
        remote.discard("a")
    api.lose = [("DELETE", "/box/a", False, LOST)]
    remote.abort_transfers()
    with pytest.raises(httpx.ReadTimeout):
        remote.discard("a")
    assert [m for m, _ in api.asked].count("DELETE") == 2


def test_another_server_that_answers_does_not_mean_deleted(monkeypatch):
    """E.g. a web server in front of dCache, while dCache itself is down."""
    auth = SimpleNamespace(headers=lambda: {}, get_httpx_auth=lambda url=None: None)
    monkeypatch.setattr("ada.api.build_ssl_kwargs", lambda auth, verify: {})
    api = DcacheAPI("https://x/api/v1", auth)
    answers = [httpx.Response(404, text="<html>Not found</html>"),
               httpx.Response(404, json={"title": "Not Found", "status": "404"})]
    api._client._transport = httpx.MockTransport(lambda request: answers[0])
    api._client._mounts = {}
    remote = AdaRemote(SimpleNamespace(_api=api), "/box")
    assert not remote.is_online()
    with pytest.raises(AdaAPIAddressError) as info:
        remote.stat("a")
    assert classify(info.value) is Kind.OFFLINE
    del answers[0]
    assert remote.is_online() and remote.stat("a") is None


def test_time_limits(monkeypatch):
    """With Ada's real client, as far as the network."""
    seen = []

    def answer(request):
        seen.append((request.method, unquote(request.url.path).rpartition("/")[2],
                     request.extensions["timeout"]["read"]))
        return httpx.Response(200, json={"fileType": "DIR", "children": []})
    auth = SimpleNamespace(headers=lambda: {}, get_httpx_auth=lambda url=None: None,
                           get_client_cert=lambda: None, get_ssl_context=lambda: None)
    monkeypatch.setattr("ada.api.build_ssl_kwargs", lambda auth, verify: {})
    api = DcacheAPI("https://x/api/v1", auth)
    api._client._transport = httpx.MockTransport(answer)
    api._client._mounts = {}
    remote = AdaRemote(SimpleNamespace(_api=api), "/box")
    remote.stat("a")
    remote.list_dir("a")
    remote.discard("a")
    remote.discard(".dcache-sync-up-1-a")
    remote.probe()
    api.get("events/channels")
    assert [t for _, _, t in seen] == [SMALL_TIME, 300, CHANGE_TIME, SMALL_TIME, 15, 300]
