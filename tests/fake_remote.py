"""An in-memory stand-in for a dCache folder, with dCache's behaviour
where it matters: write-once files, a new PNFS ID per upload, PNFS IDs
kept on move, refusing to overwrite, tape-only files."""

from __future__ import annotations

import itertools
import time
import zlib
import hashlib
from typing import Optional

from dcache_sync.models import Entry, parent_of
from dcache_sync.remote import Remote, RemoteNotFound

_ids = itertools.count(1)


class FakeRemote(Remote):
    def __init__(self, algorithms=("adler32",)) -> None:
        super().__init__()
        self.files: dict[str, dict] = {}
        self.dirs: set[str] = {""}
        self.algorithms = algorithms
        self.calls: list[str] = []
        self.fail_list: set[str] = set()

    # helpers for tests
    def write(self, rel: str, data: bytes, online: bool = True) -> None:
        if rel in self.files:
            raise FileExistsError(rel)
        d = parent_of(rel)
        while d not in self.dirs:
            self.dirs.add(d)
            d = parent_of(d)
        self.files[rel] = {"data": data, "id": f"0000{next(_ids):08d}", "online": online,
                           "mtime": time.time()}

    def read(self, rel: str) -> bytes:
        return self.files[rel]["data"]

    def _sums(self, data: bytes) -> dict:
        out = {}
        if "adler32" in self.algorithms:
            out["adler32"] = format(zlib.adler32(data) & 0xFFFFFFFF, "08x")
        if "md5" in self.algorithms:
            out["md5"] = hashlib.md5(data).hexdigest()
        return out

    def _entry(self, rel: str) -> Entry:
        if rel in self.dirs:
            return Entry(rel, True)
        f = self.files[rel]
        return Entry(rel, False, len(f["data"]), self._sums(f["data"]), f["mtime"],
                     f["id"], f["online"])

    # primitives
    def list_dir(self, rel: str) -> list[Entry]:
        self.calls.append(f"list {rel}")
        if rel in self.fail_list:
            raise ConnectionError("simulated network error")
        if rel not in self.dirs:
            raise RemoteNotFound(rel)
        kids = [p for p in list(self.files) + list(self.dirs) if p and parent_of(p) == rel]
        return [self._entry(p) for p in sorted(kids)]

    def stat(self, rel: str) -> Optional[Entry]:
        if rel in self.dirs or rel in self.files:
            return self._entry(rel)
        return None

    def put(self, local_path: str, rel: str) -> None:
        self.calls.append(f"put {rel}")
        if parent_of(rel) not in self.dirs:
            raise RuntimeError("parent missing")
        with open(local_path, "rb") as fh:
            self.write(rel, fh.read())

    def get(self, rel: str, local_path: str) -> None:
        self.calls.append(f"get {rel}")
        if not self.files[rel]["online"]:
            raise AssertionError("tried to download a tape-only file (would trigger staging)")
        with open(local_path, "wb") as fh:
            fh.write(self.files[rel]["data"])

    def move(self, old: str, new: str) -> None:
        self.calls.append(f"move {old} {new}")
        if new in self.files or new in self.dirs:
            raise FileExistsError(new)
        if old in self.files:
            self.files[new] = self.files.pop(old)
        else:
            raise NotImplementedError

    def delete(self, rel: str, is_dir: bool = False) -> None:
        self.calls.append(f"delete {rel}")
        if rel in self.files:
            del self.files[rel]
        elif rel in self.dirs:
            if any(parent_of(p) == rel for p in list(self.files) + list(self.dirs) if p):
                raise RuntimeError("directory not empty")
            self.dirs.discard(rel)
        else:
            raise RemoteNotFound(rel)

    def mkdir(self, rel: str) -> None:
        self.calls.append(f"mkdir {rel}")
        d = rel
        while d not in self.dirs:
            self.dirs.add(d)
            d = parent_of(d)
