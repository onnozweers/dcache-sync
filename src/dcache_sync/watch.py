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
from typing import Callable, Iterable, Optional

from dcache_sync.config import META_DIR
from dcache_sync.connections import hang_up
from dcache_sync.context import inherit
from dcache_sync.errors import Kind, Stopped, classify
from dcache_sync.outage import Outage, format_duration
from dcache_sync.planner import UNAVAILABLE
from dcache_sync.remote import AdaRemote, parallel_map
from dcache_sync.status import MassDelete, Phase, Problem, ProgressInfo, Space, Status, Trash
from dcache_sync.sync import MassDeleteError, Syncer
from dcache_sync.trash import look_in_dcache

logger = logging.getLogger("dcache_sync.watch")

FULL = "*full*"           # queue marker: do a full remote scan
LOCAL = "*local*"         # queue marker: something changed locally
READY = "*ready*"         # queue marker: a Subscribing thread has ended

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
    """Follows dCache storage events and puts changed directories on a queue.

    dCache closes a channel when nobody has listened to it for a while (5 minutes
    by default), and subscribing to thousands of folders may take longer. So
    first listen, and then subscribe.
    """

    #: Seconds; normally it stops at once.
    STOP_TIME = 1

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
        self._told = False                        # logged that the stream broke
        self._inherit = inherit()
        self._lock = threading.Lock()

    # ---- subscriptions ----

    def _new_channel(self) -> None:
        """Create a channel, and forget the previous one.

        dCache answers with an empty body and the channel's URL in the
        Location header. Ada (1.4.0) looks for an ID in the body, so its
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
        """The channel expired (e.g. after a laptop sleep): set up a new one. The
        full scan that follows calls ensure() for the folders."""
        with self._lock:
            self._new_channel()

    def _listen(self) -> None:
        if self.ident is None:               # not started yet
            self.start()

    def start_channel(self, dirs: set[str]) -> None:
        """Listen to a channel, and subscribe to these folders."""
        from ada.exceptions import AdaForbiddenError, AdaNotFoundError

        try:
            state = self.service._state
            self.channel_id = state.find_channel_id_by_name(self.channel_name)
            if self.channel_id is None:
                self._new_channel()
            else:
                try:
                    with self._lock:
                        self._load_existing()
                except (AdaNotFoundError, AdaForbiddenError):
                    # Channels expire when nobody listens. Or it belongs to
                    # another user, whose login we had before.
                    self._new_channel()
            self._listen()
            self.ensure(dirs)
            # Anything that changed between the scan and the subscriptions.
            self.out.put(FULL)
        except EventsUnavailable:
            raise
        except Exception as exc:
            raise EventsUnavailable(f"could not set up a dCache event channel: {exc}") from exc

    def _rel(self, full: str) -> Optional[str]:
        root = self.remote.root.rstrip("/")          # "/" with a chroot macaroon
        if full.rstrip("/") == root:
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
        self._listen()                       # it exists; this may take a while too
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

        if self.remote.cancelled.is_set() or self.stop_event.is_set():
            return None  # ensure() does it later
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

    def _subscribe_and_add(self, rel: str) -> Optional[str]:
        url = self._subscribe(rel)
        if url:                              # there may be events for it right away
            self._add(rel, url)
        return url

    def ensure(self, dirs: set[str]) -> None:
        """Subscribe to new directories, unsubscribe from removed ones."""
        workers = self.remote.concurrency
        with self._lock:
            gone = set(self.subscribed) - dirs
            if gone:
                urls = [self.subscribed.pop(rel) for rel in gone]
                for sub_id, rel in list(self.sub_paths.items()):
                    if rel in gone:
                        self.sub_paths.pop(sub_id, None)
                parallel_map(self._unsubscribe, [u for u in urls if u], workers)

            new = sorted(dirs - set(self.subscribed))
            incomplete = False
            for rel, url in zip(new, parallel_map(self._subscribe_and_add, new, workers)):
                if url is None:
                    continue
                if not url:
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

        from ada.exceptions import AdaForbiddenError, AdaNotFoundError

        self._inherit()
        backoff = 5
        last_id = None
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                for ev in self.service._stream_events(self.channel_id, last_id, timeout=300):
                    self._told = False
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
            except (AdaNotFoundError, AdaForbiddenError):
                logger.info("The dCache event channel has expired, or belongs to another "
                            "user; making a new one.")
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
                if self.stop_event.is_set():
                    return
                if time.monotonic() - started > 60:  # it did work for a while
                    self._told, backoff = False, 5
                # Once is enough: the watcher reports it if dCache is gone.
                level = logging.DEBUG if self._told else logging.INFO
                if classify(exc) is Kind.AUTH:
                    # Often just an old token. The round that follows gets a new one,
                    # or tells what the user must do.
                    logger.log(level, "dCache refused the login for its events, perhaps because "
                               "the token has expired; trying again in %ds.", backoff)
                    logger.debug("The reason: %s", exc)
                else:
                    logger.log(level, "dCache event stream interrupted (%s); reconnecting "
                               "in %ds.", exc, backoff)
                self._told = True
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
        """Only while there are no other requests."""
        self.stop_event.set()
        if self.is_alive():
            hang_up(self.remote.api._client)     # it's waiting for events
            self.join(self.STOP_TIME)


class Subscribing(threading.Thread):
    """Subscribes to folders, so that the sync doesn't have to wait for it."""

    def __init__(self, events: RemoteEvents, how: Callable[[set[str]], None], dirs: set[str],
                 out: queue.Queue) -> None:
        super().__init__(daemon=True, name="dcache-sync-subscribe")
        self.events, self.how, self.dirs, self.out = events, how, dirs, out
        #: What went wrong.
        self.error: Optional[Exception] = None
        self.seconds = 0.0
        self.ready = False
        self._inherit = inherit()

    def run(self) -> None:
        self._inherit()
        start = time.monotonic()
        try:
            self.how(self.dirs)
        except Exception as exc:
            self.error = exc
        self.seconds = time.monotonic() - start
        self.ready = True                    # is_alive() may still be true
        self.out.put(READY)


class LocalEvents:
    """Local change notifications through watchdog, if it is installed."""

    def __init__(self, root: Path, out: queue.Queue) -> None:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        meta = str(root / META_DIR)

        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):
                if event.event_type in ("opened", "closed_no_write"):
                    return                   # only reading, like we do ourselves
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
    """Keeps a folder in sync, until ``stop()``.

    ``run()`` does the work, in the thread that calls it. The other public
    methods return at once and may be called from any thread.
    """

    #: Seconds to wait before trying again: when the credentials are rejected
    #: (after maintenance, logging in may work later than the rest), and when
    #: there is no space left.
    AUTH_DELAY = 300
    FULL_DELAY = 900
    #: Don't hold up other changes for long because of a file that fails; it is
    #: tried again in a next round, after ``poll_interval``.
    RETRY_DELAYS = (10,)
    #: Look at the clock this often, to notice that the computer has slept.
    TICK = 30
    #: Seconds before trying to use events again: at first, and at most.
    EVENTS_DELAY = (60, 3600)
    #: Mention it if subscribing takes more seconds than this.
    SLOW = 30
    #: Seconds before asking again how much space there is.
    SPACE_DELAY = 600
    #: Seconds between counting what is in the trash: at least this, and at
    #: least so many times what counting took, as each folder is a request.
    TRASH_DELAY = 30
    TRASH_REST = 20

    def __init__(self, syncer: Syncer) -> None:
        self.syncer = syncer
        self.config = syncer.config
        syncer.retry_delays = self.RETRY_DELAYS
        self.queue: queue.Queue = queue.Queue()
        self.events: Optional[RemoteEvents] = None
        self.local_events: Optional[LocalEvents] = None
        #: Called when ``status`` has changed, in the thread of ``run()``.
        self.on_status: Callable[[Status], None] = lambda status: None
        self.status = Status(Phase.STARTING)
        #: How much more fits in dCache, if we know. Not always up to date.
        self.space: Optional[Space] = None
        self._space_next = 0.0
        self._asking_space: Optional[threading.Thread] = None
        #: What is in the trash in dCache, if we know.
        self.trash: Optional[Trash] = None
        self._trash_next = 0.0
        #: Then count again anyway: others may have changed it.
        self._trash_old = 0.0
        self._trash_emptied = 0
        self._made_space = False
        #: What ``_trash_state()`` was when it was counted.
        self._trash_counted: Optional[tuple[int, int]] = None
        self._counting_trash: Optional[threading.Thread] = None
        syncer.on_phase = self._on_phase
        self.stopping = threading.Event()
        self._not_paused = threading.Event()
        self._not_paused.set()
        self._finishing = False
        self._full_needed = True                    # nothing is known yet
        #: The answer to a MassDelete question: whether to delete.
        self._answer: Optional[tuple[MassDelete, bool]] = None
        self._asked: Optional[MassDelete] = None
        self.outage = Outage(syncer.remote.is_online, stop=syncer.cancelled,
                             wake=self._try_now)
        self._events_delay = self.EVENTS_DELAY[0]
        self._events_next = 0.0
        self._events_told = False
        self._subscribing: Optional[Subscribing] = None
        self._subscribe_again = False
        self._retry_soon = False
        self._settling = False

    # ---- for a user interface ----

    @property
    def progress(self) -> Optional[ProgressInfo]:
        """How far the current part of a round is, if there is one. To be
        called about every second."""
        return self.syncer.progress

    @property
    def pending(self) -> bool:
        """Whether something has changed that the last round didn't see, for
        instance while it was busy. Then "up to date" isn't true yet."""
        return self._settling or self._full_needed or not self.queue.empty()

    @property
    def finishing(self) -> bool:
        """Whether it will stop or pause after the running transfers. Then
        ``progress.busy_seconds_left`` tells how long that takes."""
        return self._finishing and self.syncer.cancelled.is_set()

    def stop(self, finish: bool = False) -> None:
        """Stop soon. Running transfers are broken off, and start again from
        the beginning next time, except large downloads; with ``finish``, they
        are finished first. To stop at once after all, call it again without
        ``finish``."""
        self.stopping.set()
        self._not_paused.set()
        self._interrupt(finish)

    def pause(self, finish: bool = False) -> None:
        """Do nothing until ``resume()``. For ``finish``, see ``stop()``."""
        self._not_paused.clear()
        self._interrupt(finish)

    def resume(self) -> None:
        """Go on. Also possible before the running transfers are finished;
        then new ones start at once."""
        if not self.stopping.is_set():
            self.syncer.resume()
        self._not_paused.set()

    def confirm_deletes(self, question: MassDelete) -> None:
        """Yes, delete the files of this question. (If more files turn out to
        be deleted by now, there will be a new question.)"""
        self._answer = (question, True)
        self.queue.put(FULL)

    def restore_deleted(self, question: MassDelete) -> None:
        """No, copy the files back from the side that still has them."""
        self._answer = (question, False)
        self.queue.put(FULL)

    def trash_changed(self, restored: bool = False) -> None:
        """Count again what is in the trash. If dCache was full, try again.
        ``restored``: files were moved out of it, so sync them."""
        self._trash_emptied += 1
        self._trash_next = 0.0
        self._made_space = self.status.phase is Phase.FULL
        self.queue.put(FULL if restored else READY)

    def trash_seen(self, trash: Trash) -> None:
        """The user interface has looked in the trash itself, and found this."""
        self.trash = trash

    def _interrupt(self, finish: bool) -> None:
        self._finishing = finish
        self.syncer.cancel(finish)
        self.queue.put(LOCAL)  # in case it's waiting for changes

    def _ready(self) -> bool:
        """Wait while we're paused. Returns False if we have to stop."""
        while True:
            # Clear this first: stop() and pause() set it last, so that either
            # we see here what they want, or the next round is broken off.
            if self.syncer.cancelled.is_set():
                self._full_needed = True
                self.syncer.cancelled.clear()
            if self.stopping.is_set():
                return False
            if self._not_paused.is_set():
                return True
            self._set_status(Phase.PAUSED)
            self._full_needed = True
            while not self._not_paused.wait(self.TICK):
                self._take_all()

    def _set_status(self, phase: Phase, message: str = "", **details) -> None:
        status = Status(phase, message, **details)
        if status != self.status:
            self.status = status
            self.on_status(status)

    def _on_phase(self, phase: Phase) -> None:
        self._settling = False
        # When we try whether a problem is over, it still exists until files
        # are being synced.
        if phase is Phase.SYNCING or not self.outage.active:
            self._set_status(phase)

    # ---- changes ----

    def _take_all(self) -> list[str]:
        items = []
        while not self.queue.empty():
            items.append(self.queue.get_nowait())
        return items

    def _try_now(self) -> bool:
        """During an outage: someone is working here, or there is a new token,
        so try again now. The queue can be emptied, because a full round follows
        anyway."""
        return (LOCAL in self._take_all() or self._made_space
                or self.syncer.remote.login_changed())

    def _remote_dirs(self) -> set[str]:
        snap = self.syncer.remote_snap
        return {p for p, e in snap.entries.items() if e.is_dir} | {""}

    # ---- rounds ----

    def _round(self, full: bool, dirty: Iterable[str] = ()) -> None:
        """Sync once. If dCache is not available, wait until it is."""
        self._use_answer()
        renewed = False                             # got new credentials for this
        while not self.syncer.cancelled.is_set():
            self._made_space = False
            before = self.syncer.changes
            try:
                if dirty and not full:
                    self.syncer.refresh_remote(dirty)
                result = self.syncer.round(full_remote_scan=full)
            except Stopped:
                return
            except MassDeleteError as exc:
                self._works_again()
                if exc.question != self._asked:
                    self._asked = exc.question
                    logger.error("%s", exc)
                self._set_status(Phase.CONFIRM, question=exc.question)
                return
            except Exception as exc:
                if self.syncer.changes > before:
                    self._works_again()
                    renewed = False
                if not renewed and self.syncer.renew_login(exc):
                    renewed = True
                elif self._wait_after(exc):
                    renewed = False
                else:
                    return
                full = True  # anything may have changed meanwhile
                continue
            self._works_again()
            self._asked = None
            report = result.report
            work = len(report.done) - len(result.plan.of("record", "drop"))
            if work or report.errors:
                logger.info("Sync round: %d change(s), %d error(s), %d postponed.",
                            work, len(report.errors), len(report.retry))
            if report.retry or result.plan.recent:
                self.queue.put(LOCAL)  # try again soon
            self._retry_soon = bool(report.errors) or any(
                skip.reason == UNAVAILABLE for skip in result.plan.skipped)
            self._set_status(Phase.IDLE, errors=len(report.errors),
                             contents=self.syncer.state.contents(),
                             skipped=len(result.plan.skipped),
                             problems=tuple(
                                 [Problem(a.path, text, True) for a, text in report.errors]
                                 + [Problem(s.path, s.reason) for s in result.plan.skipped]))
            return

    def _use_answer(self) -> None:
        answer, self._answer = self._answer, None
        if answer is None:
            return
        question, delete = answer
        if delete:
            self.syncer.approved = frozenset(
                [("delete_remote", p) for p in question.in_dcache]
                + [("delete_local", p) for p in question.locally])
            logger.info("Deleting is allowed for %d file(s).", len(self.syncer.approved))
        else:
            self.syncer.restore(question)
            logger.info("Copying back %d deleted file(s).",
                        len(question.in_dcache) + len(question.locally))

    def _works_again(self) -> None:
        if self.outage.over():
            self._restart_events()

    def _wait_after(self, exc: Exception) -> bool:
        """Wait until it makes sense to try again. False: don't."""
        kind = classify(exc)
        if self.syncer.cancelled.is_set():
            return False
        if kind in (Kind.OFFLINE, Kind.TEMPORARY):
            self._set_status(Phase.OFFLINE, str(exc))
            return self.outage.wait(f"dCache is not available ({exc}).")
        if kind is Kind.AUTH:
            self._set_status(Phase.AUTH, str(exc))
            return self.outage.wait(f"dCache refused the credentials: {exc}", "auth",
                                    self.AUTH_DELAY)
        if kind is Kind.FULL:
            self._set_status(Phase.FULL, str(exc))
            self._update_space(now=True)
            self._update_trash()
            return self.outage.wait(f"{exc}", "full", self.FULL_DELAY)
        logger.error("Sync round failed: %s", exc)
        self._set_status(Phase.ERROR, str(exc))
        return False

    # ---- space ----

    def _update_space(self, now: bool = False) -> None:
        """Ask how much space there is, now and then. Another thread does that,
        because syncing shouldn't wait for it, or fail because of it."""
        if self._asking_space is not None and self._asking_space.is_alive():
            return
        if not now and time.monotonic() < self._space_next:
            return
        self._space_next = time.monotonic() + self.SPACE_DELAY
        self._asking_space = threading.Thread(target=self._ask_space, args=(inherit(),),
                                              daemon=True, name="dcache-sync-space")
        self._asking_space.start()

    def _ask_space(self, inherited: Callable[[], None]) -> None:
        inherited()
        try:
            self.space = self.syncer.remote.space()
        except Exception as exc:
            logger.debug("Can't ask how much space there is: %s", exc)

    def _trash_state(self) -> tuple[int, int]:
        return self.syncer.remote.trashed, self._trash_emptied

    def _update_trash(self) -> None:
        """Count what is in the trash, in another thread: if we changed that, and now
        and then, because others may have done so."""
        if self._counting_trash is not None and self._counting_trash.is_alive():
            return
        now = time.monotonic()
        if now < self._trash_next or (
                self._trash_state() == self._trash_counted and now < self._trash_old):
            return
        self._counting_trash = threading.Thread(target=self._count_trash, args=(inherit(),),
                                                daemon=True, name="dcache-sync-trash")
        self._counting_trash.start()

    def _count_trash(self, inherited: Callable[[], None]) -> None:
        inherited()
        state, start, before = self._trash_state(), time.monotonic(), self.trash
        try:
            found = look_in_dcache(self.syncer.remote)
        except Stopped:                      # count when we go on
            return
        except Exception as exc:
            logger.debug("Can't count what is in the trash: %s", exc)
            delay = self.SPACE_DELAY
        else:
            if self.trash is before:         # otherwise, trash_seen() is newer
                self.trash = Trash(len(found.items), found.size)
            self._trash_counted = state
            self._trash_old = time.monotonic() + self.config.full_scan_interval
            delay = max(self.TRASH_DELAY, self.TRASH_REST * (time.monotonic() - start))
        if self._trash_emptied == state[1]:
            self._trash_next = time.monotonic() + delay
        else:
            self.queue.put(READY)            # emptied meanwhile

    def _stop_asking_space(self) -> None:
        threads = [t for t in (self._asking_space, self._counting_trash)
                   if t is not None and t.is_alive()]
        if threads and isinstance(self.syncer.remote, AdaRemote):
            hang_up(self.syncer.remote.api._client)
        for thread in threads:
            thread.join(RemoteEvents.STOP_TIME)

    # ---- events ----

    def _restart_events(self) -> None:
        """After an outage or sleep, the event stream may be waiting for data
        on a connection that no longer exists."""
        self._stop_events()
        self._events_delay = self.EVENTS_DELAY[0]
        self._events_next = 0.0

    def _stop_events(self) -> Optional[Subscribing]:
        job, self._subscribing = self._subscribing, None
        events, self.events = self.events, None
        for item in {events, job.events if job else None} - {None}:
            item.stop()
        return job

    def _update_events(self) -> None:
        """Follow the right folders. If events don't work, scan instead, and
        try now and then if they work again.

        Thousands of folders take a while, and may take minutes, so that is
        done by another thread: meanwhile, changes are synced already."""
        if not (self.config.use_events and isinstance(self.syncer.remote, AdaRemote)):
            return
        if self.syncer.remote_snap is None:
            return
        if self._subscribing is not None:
            self._subscribe_again = True         # there may be other folders by now
            return
        if self.events is not None:
            if self.events.is_alive():
                self._subscribe(self.events, self.events.ensure)
            else:
                self._events_failed(EventsUnavailable("the event stream stopped"))
        elif time.monotonic() >= self._events_next:
            events = RemoteEvents(self.syncer.remote, self.syncer.root, self.queue)
            self._subscribe(events, events.start_channel)

    def _subscribe(self, events: RemoteEvents, how: Callable[[set[str]], None]) -> None:
        self._subscribe_again = False
        self._subscribing = Subscribing(events, how, self._remote_dirs(), self.queue)
        self._subscribing.start()

    def _use_subscriptions(self) -> None:
        """See if the other thread is ready."""
        job = self._subscribing
        if job is None or not job.ready:
            return
        self._subscribing = None
        if job.error is not None:
            job.events.stop()                # it may be listening already
        if isinstance(job.error, EventsUnavailable):
            self._events_failed(job.error)
            return
        if job.error is not None:
            raise job.error
        if self.events is None:
            self.events = job.events
            self._events_told = False
            self._events_delay = self.EVENTS_DELAY[0]
            logger.info("Following dCache events for %d folder(s).%s", len(job.events.subscribed),
                        f" Subscribing took {format_duration(job.seconds)}."
                        if job.seconds >= self.SLOW else "")
        if self._subscribe_again:
            self._update_events()

    def _events_failed(self, exc: EventsUnavailable) -> None:
        self._stop_events()
        self._events_next = time.monotonic() + self._events_delay
        self._events_delay = min(self._events_delay * 2, self.EVENTS_DELAY[1])
        logger.log(
            logging.DEBUG if self._events_told else logging.WARNING,
            "dCache events are not available (%s). Until they are, the whole dCache "
            "folder is scanned every %d seconds; changes in dCache will show up "
            "with that delay.", exc, self.config.poll_interval)
        self._events_told = True

    # ---- main loop ----

    def run(self) -> None:
        if not self.config.use_events:
            logger.info("Not using dCache events; scanning every %ds.", self.config.poll_interval)
        try:
            self._run()
        except KeyboardInterrupt:
            logger.info("Stopping.")
        except Exception as exc:
            self._set_status(Phase.ERROR, str(exc) or type(exc).__name__)
            raise
        finally:
            if self.status.phase is not Phase.ERROR or self.stopping.is_set():
                self._set_status(Phase.STOPPED)
            if self.local_events:
                self.local_events.stop()
            if job := self._stop_events():
                job.join(RemoteEvents.STOP_TIME)
            self._stop_asking_space()

    def _run(self) -> None:
        # Start this first, so that no change is missed during the first round.
        try:
            self.local_events = LocalEvents(self.syncer.root, self.queue)
            self.local_events.start()
            local_poll = None
        except ImportError:
            logger.info("watchdog is not installed; scanning the local folder every 30s.")
            local_poll = 30.0

        last_full = last_local = time.monotonic()
        wall = time.time()
        while self._ready():
            self._use_subscriptions()
            soon = self._retry_soon or not self.events
            next_full = last_full + (self.config.poll_interval if soon
                                     else self.config.full_scan_interval)
            next_local = last_local + local_poll if local_poll else next_full
            timeout = min(self.TICK, max(0.0, min(next_full, next_local) - time.monotonic()))
            if self._full_needed:
                self._take_all()
                items = [FULL]
            else:
                items = self._wait_for_changes(timeout)
            if self.syncer.cancelled.is_set():
                continue
            paused, self._full_needed = self._full_needed, False
            now = time.monotonic()
            full = FULL in items or now >= next_full
            local = LOCAL in items or now >= next_local
            dirty = set(items) - {FULL, LOCAL, READY}

            if time.time() - wall > self.TICK + self.config.debounce + 30:
                if not paused:
                    logger.info("The computer has slept; looking for changes.")
                full = True
                self._restart_events()
            if full or local or dirty:
                self._round(full, dirty)
                last_local = time.monotonic()
                if full:
                    last_full = last_local
                if self.syncer.cancelled.is_set():
                    continue
                self._update_events()
            elif self._subscribing is None and (
                    self.events is None or not self.events.is_alive()):
                self._update_events()
            if self.status.phase is Phase.IDLE:
                self._update_space()
                self._update_trash()
            wall = time.time()

    def _wait_for_changes(self, timeout: float) -> list[str]:
        try:
            items = [self.queue.get(timeout=timeout)]
        except queue.Empty:
            return []
        if items == [READY]:
            return []
        # Let a burst of changes settle, then take everything at once.
        self._settling = True                # until the round has begun
        self.syncer.cancelled.wait(self.config.debounce)
        return items + self._take_all()
