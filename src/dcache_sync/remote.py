"""The remote side: a folder in dCache, reached through Ada.

:class:`Remote` defines the few primitives the sync engine needs. Tests
use an in-memory implementation; :class:`AdaRemote` is the real one.

Scanning uses one REST API call per directory: dCache returns the
children of a directory together with their size, mtime, PNFS ID,
locality and checksums, straight from its namespace database. File
content goes through a single, reused WebDAV connection.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Iterable, Optional, Sequence, TypeVar

from dcache_sync.checksum import DCACHE_NAMES
from dcache_sync.connections import hang_up, notice_dead
from dcache_sync.context import inherit
from dcache_sync.errors import Kind, ServerUnavailable, Stopped, classify
from dcache_sync.limiter import Limits
from dcache_sync.models import Entry, Snapshot, another_name, parent_of
from dcache_sync.movers import Slots, slots
from dcache_sync.status import Space

if TYPE_CHECKING:
    from dcache_sync.state import Uploads
    from ada import AdaClient

logger = logging.getLogger("dcache_sync.remote")

T = TypeVar("T")

TMP_PREFIX = ".dcache-sync-up-"

#: Usually dCache computes the checksum while it receives a file, and answers
#: within a second. But a pool may be set to read the whole file again first
#: (``csm set policy -onwrite=on``). Allow for this many bytes per second.
REREAD_SPEED = 50e6

#: Give up a transfer when the other side is gone for this many seconds, or takes no
#: data. The latter is normal for an upload when a pool is busy: the WebDAV door
#: reads nothing until the pool has started a mover for it, and waits at most 3
#: minutes for that (``webdav.mover.timeout``). If we gave up sooner, we would
#: lose our place in the queue.
DEAD_TIME = 240

#: Break off a download when no data has come for this many seconds, once it has
#: begun. (Before that, it may wait in a queue; see ``stall_timeout``.) Mostly the
#: connection is dead then, for instance because the computer has slept.
FLOW_TIME = 120

#: Seconds to wait for the answer to a small question. dCache is a busy system: an
#: answer may get lost in one of its queues, and asking again is quick.
SMALL_TIME = 60
#: The same for a request that changes something. By default dCache itself gives up
#: after 120 s. Don't ask again before: if the first request were carried out after
#: the second one, it could for instance delete a file that is new by then.
CHANGE_TIME = 150
#: Ask at most so many times, with so many seconds in between.
TRIES = 3
TRY_AGAIN = 1.0


#: Requests about poolgroups.
POOL_INFO = re.compile(r"/(units|links|poolgroups)(/|$)")

# After 10 s, Ada warns that a transfer is waiting. That mentions Ada's time limits,
# not ours; a speed limit can cause it, too; and movers.py already tells about a queue.
logging.getLogger("ada.webdav").addFilter(
    lambda record: record.funcName != "_warn_if_stalled")


class RemoteNotFound(Exception):
    """The remote path does not exist."""


def parallel_map(func: Callable[[str], Any], items: Sequence[str], workers: int) -> list:
    """``[func(i) for i in items]``, with up to ``workers`` calls at once.

    If a call raises an exception, calls that haven't started are cancelled.
    """
    if workers <= 1 or len(items) <= 1:
        return [func(i) for i in items]
    with ThreadPoolExecutor(min(workers, len(items)), "dcache-sync-api",
                            initializer=inherit()) as pool:
        return list(pool.map(func, items))


class Remote(ABC):
    """Primitives on the remote folder. All paths are relative to its root."""

    ignore: Callable[[str], bool] = staticmethod(lambda rel: False)
    #: Number of directories to list at the same time.
    concurrency: int = 8
    #: Called with the number of bytes, for each piece of a file that is
    #: sent or received, in the thread that called put() or get().
    on_transfer: Optional[Callable[[int], None]] = None
    #: The same for bytes that get() doesn't have to receive again.
    on_resume: Optional[Callable[[int], None]] = None

    def __init__(self) -> None:
        #: Our temporary files in dCache: being uploaded now, or still to be
        #: removed. (Syncer replaces this by a set that is kept on disk.)
        self.uploads: "set[str] | Uploads" = set()
        #: Set to break off scanning; it raises Stopped.
        self.cancelled = threading.Event()
        #: Number of files that were moved to a trash folder.
        self.trashed = 0
        #: To share a speed limit, replace it before the first transfer.
        self.limits = Limits()
        #: To do less at a time while dCache has a queue; see movers.py.
        self.slots: Optional[Slots] = None
        #: The address of dCache. Folders with the same one can share ``slots.movers``.
        self.server = ""

    @abstractmethod
    def list_dir(self, rel: str) -> list[Entry]:
        """Direct children of a directory. Raises RemoteNotFound."""

    @abstractmethod
    def stat(self, rel: str) -> Optional[Entry]:
        """One path, or None if it does not exist."""

    @abstractmethod
    def put(self, local_path: str, rel: str) -> None:
        """Upload a local file to a path that does not exist yet."""

    @abstractmethod
    def get(self, rel: str, local_path: str) -> None:
        """Download a file to a local path. If there is something in that already,
        it is either overwritten, or taken for the first part of the file: then only
        the rest is downloaded."""

    @abstractmethod
    def move(self, old: str, new: str) -> None:
        """Rename within the remote folder. ``new`` must not exist."""

    @abstractmethod
    def delete(self, rel: str, is_dir: bool = False) -> None:
        """Delete a file or an empty directory."""

    @abstractmethod
    def mkdir(self, rel: str) -> None:
        """Create a directory (and missing parents)."""

    def discard(self, rel: str) -> None:
        """Really delete, not to a trash folder: our own temporary files, and what is
        in the trash."""
        self.delete(rel)

    def close(self) -> None:
        pass

    def username(self) -> str:
        """Who we are for dCache, if known."""
        return ""

    def home(self) -> str:
        """The whole path of our home directory in dCache, if known. With a
        macaroon: the folder that it's for."""
        return ""

    def list_sizes(self, rel: str) -> list[Entry]:
        """Like ``list_dir()``, but maybe with only the names, kinds and sizes."""
        return self.list_dir(rel)

    def folders(self, rel: str) -> list[str]:
        """Only the names of the folders in a folder."""
        return [e.path.rpartition("/")[2] for e in self.list_dir(rel) if e.is_dir]

    def abort_transfers(self) -> None:
        """Break off running uploads and downloads; they raise an error.
        Returns at once. New ones are refused, until ``allow_transfers()``."""

    def allow_transfers(self) -> None:
        """Make transfers possible again after ``abort_transfers()``."""

    def check_auth(self) -> None:
        """Fail early if the credentials have expired, or don't fit."""

    def check_door(self) -> None:
        """Fail if the user chose a WebDAV door that can't be trusted."""

    def login_changed(self) -> bool:
        """Whether there are new credentials, that were not tried yet."""
        return False

    def renew_login(self) -> bool:
        """After dCache refused the credentials: whether we got new ones."""
        return False

    def space(self) -> Optional[Space]:
        """How much more fits in dCache, if that is known."""
        return None

    def is_online(self) -> bool:
        """Whether dCache answers. (Rejecting us is also an answer.)"""
        try:
            self.probe()
        except Exception as exc:
            return classify(exc) not in (Kind.OFFLINE, Kind.TEMPORARY)
        return True

    def probe(self) -> None:
        """A small request, to see if dCache answers."""
        self.stat("")

    # ---- built on the primitives ----

    def scan(self) -> Snapshot:
        """Scan the whole remote folder, breadth first."""
        snap = Snapshot()
        root = self.stat("")
        if root is None or not root.is_dir:
            # As for a missing local folder: never read this as "all deleted".
            raise RuntimeError(
                "The remote dcache-sync folder does not exist (any more) in dCache. "
                "Nothing was synced. If you removed it on purpose, run "
                "'dcache-sync init' again."
            )
        self.refresh(snap, [""], recursive=True)
        return snap

    def refresh(self, snap: Snapshot, dirs: Iterable[str], recursive: bool = False) -> set[str]:
        """Update a snapshot for the given directories.

        Without ``recursive``, only the direct children are re-read, plus
        any subdirectory that is new since the last scan (its contents
        are unknown). That is what dCache events need: an event says
        that something changed *in* a directory.

        Directories are listed in parallel, one level at a time. Only the
        listing itself happens in other threads; the snapshot is updated here.

        Returns the set of directories that were actually listed.
        """
        todo = list(dict.fromkeys(dirs))
        listed: set[str] = set()
        tree: dict[str, set[str]] = defaultdict(set)  # directory -> its children
        for p in snap.entries:
            tree[parent_of(p)].add(p)
        while todo:
            # First the folders above others: those say which ones there are.
            batch, todo = sorted(todo, key=lambda d: d.count("/") + bool(d)), []
            listed.update(batch)
            for d, result in zip(batch, parallel_map(self._try_list, batch, self.concurrency)):
                if d and d not in snap.entries:
                    # Gone, or its parent is still to be listed; then that adds it.
                    listed.discard(d)
                    continue
                todo += self._update(snap, tree, d, result, recursive)
            todo = [d for d in dict.fromkeys(todo) if d not in listed]
        return listed

    def _try_list(self, d: str) -> "list[Entry] | Exception":
        """List a directory; return an error instead of raising it, so that
        one directory that fails doesn't stop the others. Unless dCache is
        gone: then the others will fail too."""
        if self.cancelled.is_set():
            raise Stopped()
        try:
            return self.list_dir(d)
        except Exception as exc:
            if classify(exc) is Kind.OFFLINE and not self.is_online():
                raise ServerUnavailable(str(exc) or type(exc).__name__) from exc
            return exc

    def _update(
        self, snap: Snapshot, tree: dict[str, set[str]], d: str,
        result: "list[Entry] | Exception", recursive: bool,
    ) -> list[str]:
        """Put one listing in the snapshot. Returns the directories to list next."""
        snap.failed.discard(d)
        if isinstance(result, RemoteNotFound):
            # The directory itself is gone: drop it and its subtree.
            self._forget(snap, tree, d)
            return [parent_of(d)] if d else []
        if isinstance(result, Exception):  # network, permissions, ...
            logger.warning("Cannot list remote folder '%s': %s", d or "/", result)
            snap.failed.add(d)
            return []
        old_children = {p: snap.entries[p] for p in tree[d]}
        new_children = {e.path: e for e in result if not self.ignore(e.path)}
        for p in old_children:
            if p not in new_children:
                self._forget(snap, tree, p)
        todo = []
        for p, e in new_children.items():
            was_dir = p in old_children and old_children[p].is_dir
            snap.entries[p] = e
            tree[d].add(p)
            snap.unstable.discard(p)
            if not e.is_dir and not e.checksums:
                # No checksum yet: probably still being uploaded.
                snap.unstable.add(p)
            if e.is_dir and (recursive or not was_dir):
                todo.append(p)
        return todo

    @staticmethod
    def _forget(snap: Snapshot, tree: dict[str, set[str]], path: str) -> None:
        """Remove a path and everything in it from the snapshot."""
        if path:
            tree[parent_of(path)].discard(path)
        stack = [path]
        while stack:
            p = stack.pop()
            stack += tree.pop(p, ())
            snap.entries.pop(p, None)
            snap.unstable.discard(p)

    def put_atomic(self, local_path: str, rel: str) -> str:
        """Upload under a temporary name in the same directory, so a
        broken upload never shows up under the real name. Returns the
        temporary path; the caller moves it into place."""
        p = PurePosixPath(rel)
        tmp = str(p.with_name(f"{TMP_PREFIX}{uuid.uuid4().hex[:12]}-{p.name}"))
        try:
            self.uploads.add(tmp)  # first, in case we are killed
            self.put(local_path, tmp)
        except BaseException:
            # dCache normally removes a failed upload itself, but not always.
            self.clean_up(tmp)
            raise
        return tmp

    def clean_up(self, tmp: str) -> None:
        """Remove a temporary upload if it is there. If that fails, it is
        tried again in the next round."""
        try:
            if self.stat(tmp) is not None:
                self.discard(tmp)
                logger.info("Removed unfinished upload '%s' in dCache.", tmp)
            self.uploads.discard(tmp)
        except Exception as exc:
            logger.info("Could not remove temporary upload '%s' yet: %s", tmp, exc)


@contextmanager
def network_errors():
    """When a connection fails, Ada says what to do next, for people who use
    ada-cli: not what we do, and with Ada's own time limits. So pass on the
    error that it was caused by."""
    import httpx

    from ada.exceptions import AdaTransferError

    try:
        yield
    except AdaTransferError as exc:
        if isinstance(exc.__cause__, httpx.TransportError):
            raise exc.__cause__ from None
        raise


class AdaRemote(Remote):
    """A dCache folder, through an :class:`ada.AdaClient`."""

    def __init__(
        self,
        client: "AdaClient",
        root: str,
        door: Optional[str] = None,
        ignore: Optional[Callable[[str], bool]] = None,
        trash: Optional[str] = None,
        concurrency: int = 8,
        stall_timeout: float = 900,
        limits: Optional[Limits] = None,
    ) -> None:
        super().__init__()
        self.client = client
        self.api = client._api  # Ada's REST client; see README, "Wishes for Ada"
        self.root = "/" + root.strip("/")
        self.trash = trash
        #: Folders that exist in the trash, and a lock for each of them.
        self._trash_dirs: set[str] = set()
        self._trash_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._trash_lock = threading.Lock()
        self.concurrency = concurrency
        self.stall_timeout = stall_timeout
        self.limits = limits or Limits()
        self.slots = slots(self)
        self.server = getattr(self.api, "base_url", "")
        self._aborted = False
        if ignore is not None:
            self.ignore = ignore
        try:
            self._limit_waiting(self.api._client)
        except AttributeError as exc:
            logger.debug("Can't set time limits for the REST API: %s", exc)
        self._door = door
        self._webdav = None
        self._webdav_lock = threading.Lock()

    # ---- helpers ----

    def full(self, rel: str) -> str:
        return f"{self.root.rstrip('/')}/{rel}" if rel else self.root

    def _namespace(self, rel: str, timeout: Optional[float] = None, **params: str):
        from ada.exceptions import AdaNotFoundError
        from ada.utils import encode_path

        extra = {} if timeout is None else {"timeout": timeout}
        try:
            data = self.api.get(f"namespace/{encode_path(self.full(rel))}", params=params, **extra)
        except AdaNotFoundError:
            raise RemoteNotFound(rel) from None
        if not isinstance(data, dict):
            # E.g. the login page of the wifi in a hotel or train.
            raise ServerUnavailable("got an answer that is not from dCache")
        return data

    @staticmethod
    def _limit_waiting(client) -> None:
        """Ada waits 300 s for each answer. That is right for a large folder, but
        too long for a small question."""
        import httpx

        def limit(request) -> float:
            if not request.url.path.partition("/namespace/")[1]:
                if POOL_INFO.search(request.url.path):
                    return SMALL_TIME
                return float("inf")          # e.g. events
            if request.method == "GET":
                return float("inf") if "children" in request.url.params else SMALL_TIME
            # The name of a temporary file is never used again.
            return SMALL_TIME if TMP_PREFIX in request.url.path else CHANGE_TIME

        class Transport(httpx.BaseTransport):
            def __init__(self, inner):
                self.inner = inner

            def handle_request(self, request):
                timeout = request.extensions.get("timeout", {})
                old, new = timeout.get("read"), limit(request)
                if new < (float("inf") if old is None else old):
                    request.extensions = {**request.extensions,
                                          "timeout": {**timeout, "read": new}}
                return self.inner.handle_request(request)

            def close(self):
                self.inner.close()

        # Not sooner: dCache may still carry out a change until then.
        notice_dead(client, CHANGE_TIME)
        client._transport = Transport(client._transport)
        client._mounts = {pattern: None if t is None else Transport(t)
                          for pattern, t in client._mounts.items()}

    def _persist(self, ask: Callable[[], T], done: Callable[[], bool] = lambda: False
                 ) -> Optional[T]:
        """Do a request, and try again if dCache doesn't answer or can't do it now,
        while it does answer to others. ``done`` tells whether an earlier try was
        carried out after all; then the result is None."""
        def was_done() -> bool:
            for _ in range(TRIES):           # this answer may get lost, too
                try:
                    return done()
                except Exception as exc:
                    if self._aborted or classify(exc) not in (Kind.OFFLINE, Kind.TEMPORARY):
                        break
            return False

        for left in reversed(range(TRIES)):
            try:
                return ask()
            except Exception as exc:
                if left < TRIES - 1 and was_done():
                    return None
                if (not left or self._aborted
                        or classify(exc) not in (Kind.OFFLINE, Kind.TEMPORARY)
                        or not self.is_online()):
                    raise
                logger.info("dCache didn't carry out a request (%s); trying again.",
                            str(exc) or type(exc).__name__)
            time.sleep(TRY_AGAIN)
            if was_done():
                return None
        raise AssertionError("not reached")

    def _exists(self, path: str) -> bool:
        """With a whole dCache path."""
        from ada.exceptions import AdaNotFoundError
        from ada.utils import encode_path

        try:
            self.api.get(f"namespace/{encode_path(path)}")
        except AdaNotFoundError:
            return False
        return True

    def _move(self, old: str, new: str) -> None:
        """With whole dCache paths."""
        # Ada would list the whole folder for each file, to see that it isn't a link. We
        # know that: it's our own upload, or it comes from a listing, without the links.
        self._persist(lambda: self.client.namespace.mv(old, new, check_symlink=False),
                      lambda: not self._exists(old) and self._exists(new))

    def _delete(self, path: str) -> None:
        from ada.utils import encode_path

        self._persist(lambda: self.api.delete(f"namespace/{encode_path(path)}"),
                      lambda: not self._exists(path))

    def probe(self) -> None:
        try:
            self._namespace("", timeout=15)
        except RemoteNotFound:
            pass  # an answer, too; the scan will complain

    @staticmethod
    def _entry(rel: str, data: dict) -> Entry:
        is_dir = data.get("fileType") == "DIR"
        sums = {}
        for c in data.get("checksums") or []:
            alg = DCACHE_NAMES.get(str(c.get("type", "")).upper())
            if alg and c.get("value"):
                sums[alg] = str(c["value"]).lower()
        locality = data.get("fileLocality") or ""
        online = is_dir or not locality or "ONLINE" in locality
        mtime = data.get("mtime")
        return Entry(
            path=rel,
            is_dir=is_dir,
            size=int(data.get("size") or 0),
            checksums=sums,
            mtime=mtime / 1000 if isinstance(mtime, (int, float)) else None,
            fileid=data.get("pnfsId"),
            online=online,
            unavailable=not online and "NEARLINE" not in locality,
        )

    def webdav(self):
        with self._webdav_lock:
            if self._webdav is None and not self._aborted:
                from ada.webdav import WebdavClient, discover_webdav_door

                try:
                    self.check_door()
                    door = self._door or discover_webdav_door(self.api, self.api.auth)
                except Exception:
                    self.probe()  # Ada doesn't say it if the network is the cause
                    raise
                logger.info("Using WebDAV door %s", door)
                self._webdav = WebdavClient(door=door, auth=self.api.auth,
                                            verify=self.api.verify)
                try:
                    self._wrap_transport(self._webdav._client)
                except AttributeError as exc:
                    logger.warning("This version of Ada is not fully supported (%s): a "
                                   "transfer that hangs is not broken off, and progress is "
                                   "only counted per file.", exc)
            if self._aborted:  # possibly while we were busy here
                raise Stopped()
            return self._webdav

    def _wrap_transport(self, client) -> None:
        """Make an httpx client break off transfers that hang, keep to the speed
        limits, and report file data to ``on_transfer``.

        Ada has time limits, but no options for them or for the rest, so this
        puts a layer around the client's transport. (See README, "Wishes for
        Ada".)
        """
        import httpx

        stall_timeout, up, down = self.stall_timeout, self.limits.up, self.limits.down

        def check() -> None:
            # It was still connecting when the others were broken off.
            if self._aborted:
                raise Stopped()

        def count(n: int) -> None:
            check()
            if self.on_transfer is not None:
                self.on_transfer(n)

        my = self.slots

        class Stream(httpx.SyncByteStream):
            def __init__(self, stream, limiter):
                self.stream, self.limiter = stream, limiter

            def pieces(self, chunk):
                if self.limiter is down:     # it has been received already
                    yield chunk
                    return
                start = 0
                while start < len(chunk):
                    end = start + self.limiter.piece
                    yield chunk[start:end]
                    start = end

            def __iter__(self):
                for chunk in self.stream:
                    for piece in self.pieces(chunk):
                        yield piece
                        count(len(piece))
                        if self.limiter is up:
                            my.sent(len(piece))
                        self.limiter.wait(len(piece), check)
                        if self.limiter is up:
                            my.next()

            def close(self):
                self.stream.close()

        class Transport(httpx.BaseTransport):
            def __init__(self, inner):
                self.inner = inner

            def handle_request(self, request):
                check()
                limit = stall_timeout
                if request.method == "PUT":
                    limit += int(request.headers.get("content-length", 0)) / REREAD_SPEED
                request.extensions = {
                    **request.extensions,
                    "timeout": {**request.extensions.get("timeout", {}), "read": limit,
                                "write": DEAD_TIME},
                }
                if request.method == "PUT":
                    request = httpx.Request(
                        request.method, request.url, headers=request.headers,
                        stream=Stream(request.stream, up), extensions=request.extensions)
                my.request()
                response = self.inner.handle_request(request)
                if response.status_code < 500:       # e.g. when there was no mover in time
                    my.answered()
                if request.method == "GET" and response.status_code in (200, 206):
                    # httpcore looks at this when it starts to read the data.
                    request.extensions["timeout"]["read"] = min(limit, FLOW_TIME)
                    response.stream = Stream(response.stream, down)
                return response

            def close(self):
                self.inner.close()

        notice_dead(client, DEAD_TIME)
        client._transport = Transport(client._transport)
        # With a proxy (HTTPS_PROXY), httpx uses other transports.
        client._mounts = {pattern: None if t is None else Transport(t)
                          for pattern, t in client._mounts.items()}

    # ---- primitives ----

    def list_dir(self, rel: str) -> list[Entry]:
        return self._list(rel, checksum="true", locality="true")

    def list_sizes(self, rel: str) -> list[Entry]:
        # Checksums and locality take dCache more time.
        return self._list(rel)

    def _list(self, rel: str, **details: str) -> list[Entry]:
        data = self._namespace(rel, children="true", **details)
        if data.get("fileType", "DIR") != "DIR":
            raise RemoteNotFound(rel)
        base = f"{rel}/" if rel else ""
        result = []
        for child in data.get("children") or []:
            if child.get("fileType") not in ("REGULAR", "DIR"):
                logger.info("Skipping remote link '%s%s'.", base, child.get("fileName"))
                continue
            result.append(self._entry(base + child["fileName"], child))
        return result

    def stat(self, rel: str) -> Optional[Entry]:
        try:
            data = self._persist(
                lambda: self._namespace(rel, checksum="true", locality="true"))
        except RemoteNotFound:
            return None
        return self._entry(rel, data)

    def put(self, local_path: str, rel: str) -> None:
        webdav = self.webdav()
        # Otherwise the file gets the time of the upload. dCache has this header
        # for the ownCloud client. It only knows whole seconds.
        modified = int(os.path.getmtime(local_path))
        headers = {"X-OC-Mtime": str(modified)} if modified > 0 else None
        with network_errors():
            webdav.upload(local_path, self.full(rel), extra_headers=headers)

    def get(self, rel: str, local_path: str) -> None:
        webdav = self.webdav()
        start = os.path.getsize(local_path) if os.path.exists(local_path) else 0
        if start and hasattr(webdav, "_request_auth"):
            self._get_rest(webdav, rel, local_path, start)
        else:
            with network_errors():
                webdav.download(self.full(rel), local_path)

    def _get_rest(self, webdav, rel: str, local_path: str, start: int) -> None:
        """Like Ada's ``WebdavClient.download()``, which can only download a whole
        file. (See README, "Wishes for Ada".)"""
        import httpx

        url, credentials = webdav.url_for(self.full(rel)), webdav._credentials()
        wanted = {"Range": f"bytes={start}-", "Accept-Encoding": "identity"}
        for _ in range(6):
            headers, auth = webdav._request_auth(url, credentials, wanted)
            with webdav._client.stream("GET", url, headers=headers, auth=auth) as response:
                if response.has_redirect_location:
                    url = webdav._next_url(response)
                    continue
                if response.status_code >= 400:
                    response.read()
                    webdav._raise_for_status(response, f"The download of '{rel}'")
                if response.status_code == 206:
                    part = response.headers.get("content-range", "")
                    if not part.startswith(f"bytes {start}-"):
                        raise httpx.RemoteProtocolError(f"dCache sent another part: '{part}'")
                    if self.on_resume is not None:
                        self.on_resume(start)
                # Otherwise we get the whole file after all.
                with open(local_path, "ab" if response.status_code == 206 else "wb") as out:
                    for chunk in response.iter_bytes():
                        out.write(chunk)
                return
        raise RuntimeError(f"too many redirects while downloading '{rel}'")

    def move(self, old: str, new: str) -> None:
        self._move(self.full(old), self.full(new))

    def delete(self, rel: str, is_dir: bool = False) -> None:
        if self.trash and not is_dir:
            self._to_trash(rel)
        else:
            self._delete(self.full(rel))

    def _to_trash(self, rel: str) -> None:
        """Move a file to ``<trash>/<date>/<path>``."""
        from ada.exceptions import AdaAPIError, AdaError, AdaPathError

        target = f"{self.trash.rstrip('/')}/{date.today().isoformat()}/{rel}"
        folder = parent_of(target)
        known = folder in self._trash_dirs
        try:
            self._make_trash_dir(folder)
        except AdaError:
            self._trash_dirs.clear()         # perhaps someone has emptied the trash
            self._make_trash_dir(folder)
        for last in (False, True):
            try:
                self._move(self.full(rel), target)
                with self._trash_lock:
                    self.trashed += 1
                return
            except AdaPathError:             # deleted before today: keep both
                if last:
                    raise
                target = another_name(target)
            except AdaAPIError as exc:
                if last or not known or exc.status_code in (401, 403, 404):
                    raise
                self._trash_dirs.clear()     # the same
                self._make_trash_dir(folder)

    def _make_trash_dir(self, folder: str) -> None:
        """With one request for each new folder; other threads can make others."""
        if folder in self._trash_dirs:
            return
        with self._trash_lock:
            lock = self._trash_locks[folder]
        with lock:
            if folder in self._trash_dirs:
                return
            if folder == self.trash.rstrip("/"):
                self.client.namespace.mkdir(folder, recursive=True)
            else:
                from ada.exceptions import AdaAPIError
                from ada.utils import encode_path

                parent, name = parent_of(folder), PurePosixPath(folder).name
                self._make_trash_dir(parent)
                try:
                    self.api.post(f"namespace/{encode_path(parent)}",
                                  json={"action": "mkdir", "name": name})
                except AdaAPIError:
                    self.client.namespace.mkdir(folder)      # fine if it exists
            self._trash_dirs.add(folder)

    def discard(self, rel: str) -> None:
        self._delete(self.full(rel))

    def mkdir(self, rel: str) -> None:
        self._persist(lambda: self.client.namespace.mkdir(self.full(rel), recursive=True),
                      lambda: self._exists(self.full(rel)))

    def username(self) -> str:
        return self.client.whoami().username or ""

    def home(self) -> str:
        from dcache_sync.macaroon import parse

        # The home directory of a macaroon is that of who made it.
        macaroon = parse(getattr(self.client.auth, "token", None) or "")
        return macaroon.path if macaroon else self.client.whoami().home or ""

    def folders(self, rel: str) -> list[str]:
        # Without checksums and locality, which take dCache more time.
        data = self._namespace(rel, children="true")
        if data.get("fileType", "DIR") != "DIR":
            raise RemoteNotFound(rel)
        return [c["fileName"] for c in data.get("children") or [] if c.get("fileType") == "DIR"]

    def check_auth(self) -> None:
        # Ada raises AdaTokenExpiredError when a token expires within 60 s,
        # with a message that says how to get a new one. For an oidc-agent
        # account, validate() gets a fresh token first (see AgentToken).
        from dcache_sync import macaroon

        auth = self.client.auth
        folders = (self.root, self.trash) if self.trash else (self.root,)
        if isinstance(auth, macaroon.TokenFile):
            auth.require(*folders)
        elif token := getattr(auth, "token", None):          # e.g. $BEARER_TOKEN
            macaroon.check(token, *folders)
        auth.validate()

    def check_door(self) -> None:
        # Ada only does this in its own upload() and download().
        from ada.webdav import check_door

        from dcache_sync.macaroon import LoginProblem

        if not self._door:
            return
        if not self._door.lower().startswith("https://"):
            raise LoginProblem(
                f"The address of the WebDAV door must start with 'https://': '{self._door}'. "
                "Otherwise your password or token could be read on the way.")
        check_door(self.api, self._door)

    def login_changed(self) -> bool:
        from dcache_sync.agent import AgentToken
        from dcache_sync.macaroon import TokenFile

        auth = self.client.auth
        return isinstance(auth, (TokenFile, AgentToken)) and auth.changed()

    def renew_login(self) -> bool:
        from dcache_sync.agent import AgentToken

        auth = self.client.auth
        return isinstance(auth, AgentToken) and auth.renew()

    def space(self) -> Optional[Space]:
        from dcache_sync.space import ask

        return ask(self)

    def abort_transfers(self) -> None:
        # Without the lock: webdav() may hold it while it waits for dCache.
        self._aborted = True
        client = self._webdav
        if client is not None:
            hang_up(client._client)

    def allow_transfers(self) -> None:
        if self._aborted:
            if self._webdav is not None:  # nothing uses it any more
                self._webdav.close()
            self._webdav = None
            self._aborted = False

    def close(self) -> None:
        if self._webdav is not None:
            self._webdav.close()
        self.client.close()
