"""Watch mode: keep syncing as things change.

* **Local changes** come from ``watchdog`` (inotify, FSEvents,
  ReadDirectoryChangesW). Without watchdog, the local folder is scanned
  every 30 seconds; that is cheap, because unchanged files are
  recognised by size, mtime and inode.
* **Remote changes** come from dCache storage events (inotify over
  Server-Sent Events). dCache events are per directory, so dcache-sync
  subscribes to every directory in the folder and follows new ones as
  they appear. An event only makes dcache-sync re-list *that* directory.
* If events can't be used (not enabled on the server, too many
  directories, connection keeps failing), dcache-sync falls back to scanning
  the whole remote folder every ``poll_interval`` seconds, and says so.
* Even when events work, a full scan runs every ``full_scan_interval``
  seconds, as a safety net for missed events.
"""

from __future__ import annotations

import hashlib
import logging
import queue
import threading
import time
from pathlib import Path
from typing import Optional

from dcache_sync.config import META_DIR
from dcache_sync.remote import AdaRemote, parallel_map
from dcache_sync.sync import MassDeleteError, Syncer

logger = logging.getLogger("dcache_sync.watch")

FULL = "*full*"           # queue marker: do a full remote scan
LOCAL = "*local*"         # queue marker: something changed locally

#: The events to subscribe to: only real changes. By default dCache also
#: reports reading (IN_OPEN, IN_CLOSE_NOWRITE, IN_ACCESS). Our own listings
#: cause those, so reacting to them would make us list folders forever.
CHANGE_EVENTS = [
    "IN_CREATE", "IN_CLOSE_WRITE", "IN_ATTRIB", "IN_DELETE", "IN_DELETE_SELF",
    "IN_MOVED_FROM", "IN_MOVED_TO", "IN_MOVE_SELF",
]


class EventsUnavailable(Exception):
    pass


class RemoteEvents(threading.Thread):
    """Follows dCache storage events and puts changed directories on a queue."""

    def __init__(self, remote: AdaRemote, root: Path, out: queue.Queue) -> None:
        super().__init__(daemon=True, name="dcache-sync-events")
        from ada.services.events import AdaState, EventService

        self.remote = remote
        self.out = out
        self.service = EventService(remote.api, state=AdaState(root / META_DIR / "ada-state"))
        key = hashlib.sha1(f"{root}|{remote.root}".encode()).hexdigest()[:10]
        self.channel_name = f"dcache-sync-{key}"
        self.channel_id: Optional[str] = None
        self.subscribed: dict[str, str] = {}      # relative dir -> subscription URL
        self.sub_paths: dict[str, str] = {}       # subscription id -> relative dir
        self.stop_event = threading.Event()
        self.healthy = False
        self._lock = threading.Lock()

    # ---- subscriptions ----

    def _new_channel(self) -> None:
        """Create a channel, and forget the previous one.

        dCache answers with an empty body and the channel's URL in the
        Location header. Ada (1.1.2) looks for an ID in the body, so its
        own method can't be used. (See README, "Wishes for Ada".)
        """
        api, state = self.remote.api, self.service._state
        while old := state.find_channel_id_by_name(self.channel_name):
            state.delete_channel_files(old)
        response = api.post_raw("events/channels", json={})
        if response.status_code >= 400:
            api._handle_response(response)  # raises the matching Ada exception
        channel_id = response.headers.get("location", "").rstrip("/").rsplit("/", 1)[-1]
        if not channel_id:
            raise EventsUnavailable("dCache did not return the address of the new event channel")
        state.save_channel_name(channel_id, self.channel_name)
        self.channel_id = channel_id
        self.subscribed.clear()
        self.sub_paths.clear()

    def _replace_channel(self) -> None:
        """The channel expired (e.g. after a laptop sleep): set up a new one."""
        with self._lock:
            dirs = set(self.subscribed)
            self._new_channel()
        # Folders that are gone by now are skipped. The full scan that
        # follows finds out, and ensure() is called again after it.
        self.ensure(dirs, remove=False)

    def start_channel(self, dirs: set[str]) -> None:
        from ada.exceptions import AdaNotFoundError

        try:
            state = self.service._state
            self.channel_id = state.find_channel_id_by_name(self.channel_name)
            if self.channel_id is None:
                self._new_channel()
            else:
                try:
                    self._load_existing()
                except AdaNotFoundError:  # channels expire when nobody listens
                    self._new_channel()
            self.ensure(dirs)
            # Anything that changed between the scan and the subscriptions.
            self.out.put(FULL)
        except EventsUnavailable:
            raise
        except Exception as exc:
            raise EventsUnavailable(f"could not set up a dCache event channel: {exc}") from exc

    def _rel(self, full: str) -> Optional[str]:
        root = self.remote.root
        if full == root:
            return ""
        if full.startswith(root + "/"):
            return full[len(root) + 1:]
        return None

    def _load_existing(self) -> None:
        """Learn which folder each subscription of the channel is for.

        Also picks up the subscriptions of a reused channel, so they
        aren't duplicated. Only unknown subscriptions are looked up.
        """
        api = self.remote.api
        urls = api.get(f"events/channels/{self.channel_id}/subscriptions") or []
        unknown = [u for u in urls if self._sub_id(u) not in self.sub_paths]
        for url, rel in zip(unknown, parallel_map(self._look_up, unknown,
                                                  self.remote.concurrency)):
            if rel is not None:
                self._add(rel, url)

    @staticmethod
    def _sub_id(url: str) -> str:
        return url.rstrip("/").rsplit("/", 1)[-1]

    def _add(self, rel: str, url: str) -> None:
        self.subscribed[rel] = url
        self.sub_paths[self._sub_id(url)] = rel

    def _look_up(self, url: str) -> Optional[str]:
        """The folder a subscription is for, or None if it can't be found."""
        try:
            return self._rel((self.remote.api.get_absolute(url) or {}).get("path", ""))
        except Exception:
            return None

    def _subscribe(self, rel: str) -> Optional[str]:
        """Subscribe to one folder. Returns the URL of the subscription, ""
        if it already existed, or None if the folder or channel is gone.

        Ada's own method doesn't return the URL; looking it up afterwards
        would take an extra request per folder.
        """
        from ada.exceptions import AdaNotFoundError

        api = self.remote.api
        response = api.post_raw(f"events/channels/{self.channel_id}/subscriptions/inotify",
                                json={"path": self.remote.full(rel),
                                      "flags": CHANGE_EVENTS})
        if response.status_code == 409:
            return ""
        try:
            if response.status_code >= 400:
                api._handle_response(response)  # raises the matching Ada exception
        except AdaNotFoundError:
            # The folder was just removed (its parent gets an event),
            # or the channel expired (run() will replace it).
            logger.debug("Not found when subscribing to '%s'.", rel)
            return None
        except Exception as exc:
            raise EventsUnavailable(
                f"could not subscribe to events for '{rel or '/'}': {exc}") from exc
        return response.headers.get("location", "")

    def _unsubscribe(self, url: str) -> None:
        api = self.remote.api
        if not url.startswith(api.base_url):
            return
        try:
            api.delete(url[len(api.base_url):].lstrip("/"))
        except Exception as exc:
            logger.debug("Could not remove subscription %s: %s", url, exc)

    def ensure(self, dirs: set[str], remove: bool = True) -> None:
        """Subscribe to new directories, unsubscribe from removed ones."""
        workers = self.remote.concurrency
        with self._lock:
            gone = set(self.subscribed) - dirs if remove else set()
            if gone:
                urls = [self.subscribed.pop(rel) for rel in gone]
                for sub_id, rel in list(self.sub_paths.items()):
                    if rel in gone:
                        self.sub_paths.pop(sub_id, None)
                parallel_map(self._unsubscribe, [u for u in urls if u], workers)

            new = sorted(dirs - set(self.subscribed))
            incomplete = False
            for rel, url in zip(new, parallel_map(self._subscribe, new, workers)):
                if url is None:
                    continue
                if url:
                    self._add(rel, url)
                else:
                    self.subscribed[rel] = ""
                    incomplete = True
                # List it once more: files may have appeared before we subscribed.
                self.out.put(rel)
            if incomplete:
                try:
                    self._load_existing()
                except Exception as exc:
                    # Not fatal: _on_event looks up subscriptions it doesn't know.
                    logger.debug("Could not list the subscriptions: %s", exc)

    # ---- streaming ----

    def run(self) -> None:
        import httpx

        from ada.exceptions import AdaNotFoundError

        backoff = 5
        last_id = None
        while not self.stop_event.is_set():
            try:
                for ev in self.service._stream_events(self.channel_id, last_id, timeout=300):
                    self.healthy = True
                    backoff = 5
                    last_id = ev.get("id") or last_id
                    self._on_event(ev)
                    if self.stop_event.is_set():
                        return
                # The server closed the stream; don't reconnect in a tight loop.
                self.stop_event.wait(1)
            except httpx.ReadTimeout:
                # Nothing happened for a while. Reconnect, in case the
                # connection is dead; last_id makes dCache resend what we missed.
                logger.debug("No dCache events for a while; reconnecting.")
            except AdaNotFoundError:
                logger.info("The dCache event channel has expired; making a new one.")
                last_id = None
                try:
                    self._replace_channel()
                except Exception as exc:
                    logger.warning("Could not make a new event channel (%s); "
                                   "trying again in %ds.", exc, backoff)
                    self.stop_event.wait(backoff)
                    backoff = min(backoff * 2, 300)
                self.out.put(FULL)  # we may have missed events
            except Exception as exc:
                self.healthy = False
                logger.warning("dCache event stream interrupted (%s); reconnecting in %ds.",
                               exc, backoff)
                self.out.put(FULL)  # we may have missed events
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 300)

    def _on_event(self, ev: dict) -> None:
        # Ada builds {"event": <type>, "id": .., **data}; for inotify events
        # the data has its own "event" key ({"name", "mask", "cookie"}),
        # which replaces the type. So an inotify event shows up here as a
        # dict under "event". (See README, "Wishes for Ada".)
        info = ev.get("event")
        if isinstance(info, dict):
            mask = info.get("mask") or []
        elif info == "inotify":
            mask = ev.get("mask") or []
        else:
            return
        if not set(mask) & {*CHANGE_EVENTS, "IN_Q_OVERFLOW"}:
            return
        sub = ev.get("subscription", "")
        sub_id = self._sub_id(sub)
        rel = self.sub_paths.get(sub_id)
        if rel is None:
            rel = self._look_up(sub)
            if rel is None:
                self.out.put(FULL)
                return
            self.sub_paths[sub_id] = rel
        if "IN_Q_OVERFLOW" in mask:
            self.out.put(FULL)
        else:
            self.out.put(rel)

    def stop(self) -> None:
        self.stop_event.set()


class LocalEvents:
    """Local change notifications through watchdog, if it is installed."""

    def __init__(self, root: Path, out: queue.Queue) -> None:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        meta = str(root / META_DIR)

        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):
                paths = [getattr(event, "src_path", ""), getattr(event, "dest_path", "")]
                if all(not p or str(p).startswith(meta) for p in paths):
                    return
                out.put(LOCAL)

        self.observer = Observer()
        self.observer.schedule(Handler(), str(root), recursive=True)

    def start(self) -> None:
        self.observer.start()

    def stop(self) -> None:
        self.observer.stop()


class Watcher:
    def __init__(self, syncer: Syncer) -> None:
        self.syncer = syncer
        self.config = syncer.config
        self.queue: queue.Queue = queue.Queue()
        self.events: Optional[RemoteEvents] = None
        self.local_events: Optional[LocalEvents] = None
        self.stopping = threading.Event()

    def stop(self) -> None:
        self.stopping.set()
        self.queue.put(LOCAL)

    def _remote_dirs(self) -> set[str]:
        snap = self.syncer.remote_snap
        return {p for p, e in snap.entries.items() if e.is_dir} | {""}

    def _round(self, full: bool) -> None:
        try:
            result = self.syncer.round(full_remote_scan=full)
            work = len(result.report.done) - len(result.plan.of("record", "drop"))
            if work or result.report.errors:
                logger.info("Sync round: %d change(s), %d error(s), %d postponed.",
                            work, len(result.report.errors), len(result.report.retry))
            if result.report.retry:
                self.queue.put(LOCAL)  # try again soon
        except MassDeleteError as exc:
            logger.error("%s", exc)
        except Exception as exc:
            if type(exc).__name__ in ("AdaTokenExpiredError", "AdaAuthenticationError"):
                logger.error("dCache refused the credentials: %s", exc)
            else:
                logger.error("Sync round failed: %s", exc)

    def _start_events(self) -> None:
        if not (self.config.use_events and isinstance(self.syncer.remote, AdaRemote)):
            logger.info("Not using dCache events; scanning every %ds.", self.config.poll_interval)
            return
        try:
            self.events = RemoteEvents(self.syncer.remote, self.syncer.root, self.queue)
            self.events.start_channel(self._remote_dirs())
            self.events.start()
            logger.info("Following dCache events for %d folder(s).", len(self.events.subscribed))
        except EventsUnavailable as exc:
            self.events = None
            logger.warning(
                "dCache events are not available (%s). Falling back to a full scan of "
                "the dCache folder every %d seconds; changes in dCache will show up "
                "with that delay.", exc, self.config.poll_interval)

    def run(self) -> None:
        self._round(full=True)
        try:
            self.local_events = LocalEvents(self.syncer.root, self.queue)
            self.local_events.start()
            local_poll = None
        except ImportError:
            logger.info("watchdog is not installed; scanning the local folder every 30s.")
            local_poll = 30.0
        self._start_events()

        interval = self.config.full_scan_interval if self.events else self.config.poll_interval
        next_full = time.monotonic() + interval
        next_local = time.monotonic() + (local_poll or 1e18)
        try:
            while not self.stopping.is_set():
                timeout = max(0.0, min(next_full, next_local) - time.monotonic())
                dirty, full, local = set(), False, False
                try:
                    item = self.queue.get(timeout=timeout)
                    # Let a burst of changes settle, then take everything at once.
                    self.stopping.wait(self.config.debounce)
                    if self.stopping.is_set():
                        break
                    items = [item]
                    while not self.queue.empty():
                        items.append(self.queue.get_nowait())
                except queue.Empty:
                    items = []
                for item in items:
                    if item == FULL:
                        full = True
                    elif item == LOCAL:
                        local = True
                    else:
                        dirty.add(item)
                now = time.monotonic()
                if now >= next_full:
                    full = True
                if now >= next_local:
                    local, next_local = True, now + local_poll
                if self.events and not self.events.healthy and self.events.is_alive() is False:
                    full = True
                if full:
                    next_full = now + interval
                    self._round(full=True)
                elif dirty or local:
                    if dirty:
                        self.syncer.refresh_remote(dirty)
                    self._round(full=False)
                else:
                    continue
                if self.events:
                    try:
                        self.events.ensure(self._remote_dirs())
                    except EventsUnavailable as exc:
                        logger.warning("%s; falling back to scanning every %ds.",
                                       exc, self.config.poll_interval)
                        self.events.stop()
                        self.events = None
                        interval = self.config.poll_interval
        except KeyboardInterrupt:
            logger.info("Stopping.")
        finally:
            if self.local_events:
                self.local_events.stop()
            if self.events:
                self.events.stop()
