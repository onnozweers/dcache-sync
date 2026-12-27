"""The sync state: what both sides agreed on after the last sync.

Kept in SQLite in ``<local root>/.dcache-sync/state.db``. Each completed
action is committed on its own, so after a crash or a lost connection
the next round simply continues from what was actually done.

The main tables:

* ``base``: one row per synced path (the "base" of the three-way
  comparison between local, remote and last-known state).
* ``local_cache``: checksums of local files, keyed on size, mtime and
  inode, so unchanged files don't have to be read again at every scan.
* ``uploads``: temporary files in dCache that we have to remove, unless they
  are moved into place.
"""

from __future__ import annotations

import sqlite3
import threading
from functools import wraps
from pathlib import Path
from typing import Iterator, Optional

from dcache_sync.models import BaseRecord
from dcache_sync.status import Contents

SCHEMA = """
CREATE TABLE IF NOT EXISTS base (
    path TEXT PRIMARY KEY,
    is_dir INTEGER NOT NULL,
    size INTEGER NOT NULL DEFAULT 0,
    checksum TEXT,
    remote_fileid TEXT,
    local_mtime_ns INTEGER
);
CREATE TABLE IF NOT EXISTS local_cache (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    fileid TEXT,
    adler32 TEXT,
    md5 TEXT
);
CREATE TABLE IF NOT EXISTS uploads (
    path TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def _locked(method):
    """Transfers save their results from several threads, over one connection."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class Uploads:
    """The temporary uploads, as a set that survives a crash."""

    def __init__(self, state: "State") -> None:
        self.add = state.add_upload
        self.discard = state.drop_upload
        self._all = state.uploads

    def __iter__(self) -> Iterator[str]:
        return iter(self._all())


class State:
    def __init__(self, db_path: Path) -> None:
        self._lock = threading.RLock()
        db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    # ---- base ----

    @_locked
    def base(self) -> dict[str, BaseRecord]:
        rows = self._db.execute(
            "SELECT path, is_dir, size, checksum, remote_fileid, local_mtime_ns FROM base"
        )
        return {
            r[0]: BaseRecord(r[0], bool(r[1]), r[2], r[3], r[4], r[5]) for r in rows
        }

    @_locked
    def put(self, record: BaseRecord) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO base VALUES (?, ?, ?, ?, ?, ?)",
            (record.path, int(record.is_dir), record.size, record.checksum,
             record.remote_fileid, record.local_mtime_ns),
        )
        self._db.commit()

    @_locked
    def drop(self, path: str) -> None:
        self._db.execute("DELETE FROM base WHERE path = ?", (path,))
        self._db.commit()

    @_locked
    def move(self, old: str, new: str) -> None:
        """Rename the record of a file."""
        with self._db:
            for table in ("base", "local_cache"):
                self._db.execute(f"DELETE FROM {table} WHERE path = ?", (new,))
                self._db.execute(f"UPDATE {table} SET path = ? WHERE path = ?", (new, old))

    @_locked
    def count(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM base WHERE is_dir = 0").fetchone()[0]

    @_locked
    def contents(self) -> Contents:
        """How much is synced."""
        found = {is_dir: (number, size) for is_dir, number, size in self._db.execute(
            "SELECT is_dir, COUNT(*), SUM(size) FROM base GROUP BY is_dir")}
        files, size = found.get(0, (0, 0))
        return Contents(files, found.get(1, (0, 0))[0], size)

    # ---- local checksum cache ----

    @_locked
    def cached_checksums(
        self, path: str, size: int, mtime_ns: int, fileid: str
    ) -> Optional[dict[str, str]]:
        row = self._db.execute(
            "SELECT size, mtime_ns, fileid, adler32, md5 FROM local_cache WHERE path = ?",
            (path,),
        ).fetchone()
        if row is None or row[0] != size or row[1] != mtime_ns or row[2] != fileid:
            return None
        result = {}
        if row[3]:
            result["adler32"] = row[3]
        if row[4]:
            result["md5"] = row[4]
        return result

    @_locked
    def cache_checksums(
        self, path: str, size: int, mtime_ns: int, fileid: str, checksums: dict[str, str]
    ) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO local_cache VALUES (?, ?, ?, ?, ?, ?)",
            (path, size, mtime_ns, fileid, checksums.get("adler32"), checksums.get("md5")),
        )
        self._db.commit()

    @_locked
    def forget_cache(self, existing: set[str]) -> None:
        """Remove cache rows for files that no longer exist locally."""
        stale = [
            p for (p,) in self._db.execute("SELECT path FROM local_cache") if p not in existing
        ]
        with self._db:
            self._db.executemany("DELETE FROM local_cache WHERE path = ?", [(p,) for p in stale])

    # ---- temporary uploads ----

    @_locked
    def uploads(self) -> list[str]:
        return [p for (p,) in self._db.execute("SELECT path FROM uploads")]

    @_locked
    def add_upload(self, path: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO uploads VALUES (?)", (path,))
        self._db.commit()

    @_locked
    def drop_upload(self, path: str) -> None:
        self._db.execute("DELETE FROM uploads WHERE path = ?", (path,))
        self._db.commit()

    # ---- meta ----

    def get_meta(self, key: str) -> Optional[str]:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
        self._db.commit()

    def paths(self) -> Iterator[str]:
        for (p,) in self._db.execute("SELECT path FROM base"):
            yield p
