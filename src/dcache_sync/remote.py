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
import uuid
from abc import ABC, abstractmethod
from collections import deque
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Callable, Iterable, Optional

from dcache_sync.checksum import DCACHE_NAMES
from dcache_sync.models import Entry, Snapshot, is_under, parent_of

if TYPE_CHECKING:
    from ada import AdaClient

logger = logging.getLogger("dcache_sync.remote")

TMP_PREFIX = ".dcache-sync-up-"


class RemoteNotFound(Exception):
    """The remote path does not exist."""


class Remote(ABC):
    """Primitives on the remote folder. All paths are relative to its root."""

    ignore: Callable[[str], bool] = staticmethod(lambda rel: False)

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
        """Download a file to a local path (which is overwritten)."""

    @abstractmethod
    def move(self, old: str, new: str) -> None:
        """Rename within the remote folder. ``new`` must not exist."""

    @abstractmethod
    def delete(self, rel: str, is_dir: bool = False) -> None:
        """Delete a file or an empty directory."""

    @abstractmethod
    def mkdir(self, rel: str) -> None:
        """Create a directory (and missing parents)."""

    def close(self) -> None:
        pass

    def check_auth(self) -> None:
        """Fail early if the credentials have expired."""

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

        Returns the set of directories that were actually listed.
        """
        queue = deque(dict.fromkeys(dirs))
        listed: set[str] = set()
        while queue:
            d = queue.popleft()
            if d in listed:
                continue
            listed.add(d)
            snap.failed.discard(d)
            try:
                children = self.list_dir(d)
            except RemoteNotFound:
                # The directory itself is gone: drop it and its subtree.
                for p in [p for p in snap.entries if is_under(p, d)]:
                    del snap.entries[p]
                if d:
                    queue.append(parent_of(d))
                continue
            except Exception as exc:  # network, permissions, ...
                logger.warning("Cannot list remote folder '%s': %s", d or "/", exc)
                snap.failed.add(d)
                continue
            old_children = {
                p: e for p, e in snap.entries.items() if parent_of(p) == d and p != d
            }
            new_children = {e.path: e for e in children if not self.ignore(e.path)}
            for p, e in old_children.items():
                if p not in new_children:
                    for sub in [s for s in snap.entries if is_under(s, p)]:
                        del snap.entries[sub]
                        snap.unstable.discard(sub)
            for p, e in new_children.items():
                was_dir = p in old_children and old_children[p].is_dir
                snap.entries[p] = e
                snap.unstable.discard(p)
                if not e.is_dir and not e.checksums:
                    # No checksum yet: probably still being uploaded.
                    snap.unstable.add(p)
                if e.is_dir and (recursive or not was_dir):
                    queue.append(p)
        return listed

    def put_atomic(self, local_path: str, rel: str) -> str:
        """Upload under a temporary name in the same directory, so a
        broken upload never shows up under the real name. Returns the
        temporary path; the caller moves it into place."""
        p = PurePosixPath(rel)
        tmp = str(p.with_name(f"{TMP_PREFIX}{uuid.uuid4().hex[:12]}-{p.name}"))
        self.put(local_path, tmp)
        return tmp


class AdaRemote(Remote):
    """A dCache folder, through an :class:`ada.AdaClient`."""

    def __init__(
        self,
        client: "AdaClient",
        root: str,
        door: Optional[str] = None,
        ignore: Optional[Callable[[str], bool]] = None,
        trash: Optional[str] = None,
    ) -> None:
        self.client = client
        self.api = client._api  # Ada's REST client; see README, "Wishes for Ada"
        self.root = "/" + root.strip("/")
        self.trash = trash
        if ignore is not None:
            self.ignore = ignore
        self._door = door
        self._webdav = None

    # ---- helpers ----

    def full(self, rel: str) -> str:
        return f"{self.root}/{rel}" if rel else self.root

    def _namespace(self, rel: str, **params: str):
        from ada.exceptions import AdaNotFoundError
        from ada.utils import encode_path

        try:
            return self.api.get(f"namespace/{encode_path(self.full(rel))}", params=params)
        except AdaNotFoundError:
            raise RemoteNotFound(rel) from None

    @staticmethod
    def _entry(rel: str, data: dict) -> Entry:
        is_dir = data.get("fileType") == "DIR"
        sums = {}
        for c in data.get("checksums") or []:
            alg = DCACHE_NAMES.get(str(c.get("type", "")).upper())
            if alg and c.get("value"):
                sums[alg] = str(c["value"]).lower()
        locality = data.get("fileLocality") or ""
        mtime = data.get("mtime")
        return Entry(
            path=rel,
            is_dir=is_dir,
            size=int(data.get("size") or 0),
            checksums=sums,
            mtime=mtime / 1000 if isinstance(mtime, (int, float)) else None,
            fileid=data.get("pnfsId"),
            online=is_dir or not locality or "ONLINE" in locality,
        )

    def webdav(self):
        if self._webdav is None:
            from ada.webdav import WebdavClient, discover_webdav_door

            door = self._door or discover_webdav_door(self.api, self.api.auth)
            logger.info("Using WebDAV door %s", door)
            self._webdav = WebdavClient(door=door, auth=self.api.auth, verify=self.api.verify)
        return self._webdav

    # ---- primitives ----

    def list_dir(self, rel: str) -> list[Entry]:
        data = self._namespace(rel, children="true", checksum="true", locality="true")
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
            data = self._namespace(rel, checksum="true", locality="true")
        except RemoteNotFound:
            return None
        return self._entry(rel, data)

    def put(self, local_path: str, rel: str) -> None:
        self.webdav().upload(local_path, self.full(rel))

    def get(self, rel: str, local_path: str) -> None:
        self.webdav().download(self.full(rel), local_path)

    def move(self, old: str, new: str) -> None:
        self.client.namespace.mv(self.full(old), self.full(new))

    def delete(self, rel: str, is_dir: bool = False) -> None:
        from ada.utils import encode_path

        if self.trash and not is_dir:
            name = f"{uuid.uuid4().hex[:8]}-{rel.replace('/', '__')}"
            self.client.namespace.mv(self.full(rel), f"{self.trash.rstrip('/')}/{name}")
            return
        self.api.delete(f"namespace/{encode_path(self.full(rel))}")

    def mkdir(self, rel: str) -> None:
        self.client.namespace.mkdir(self.full(rel), recursive=True)

    def check_auth(self) -> None:
        # Ada raises AdaTokenExpiredError when a token expires within 60 s,
        # with a message that says how to get a new one. An oidc-agent
        # account gets a fresh token for every request instead.
        self.client.auth.validate()

    def close(self) -> None:
        if self._webdav is not None:
            self._webdav.close()
        self.client.close()
