# dcache-sync

Two-way sync between a local folder and a folder in dCache, without a
Nextcloud (or any other) server in between. dcache-sync talks to the dCache
REST API and a WebDAV door directly, through
[ADA (dcache-pyclient)](https://github.com/sara-nl/dcache-pyclient).

**Status: prototype (0.1).** The sync engine is tested against an
in-memory stand-in that behaves like dCache where it matters, and the
Ada adapter against recorded-style API responses. It has **not yet run
against a live dCache instance.** See "To verify on a real dCache" below.

## Usage

```
pip install -e '.[watch]'          # watchdog is optional but recommended

dcache-sync init ~/dCache /pnfs/example.org/data/users/alice/sync \
       --api https://dcache.example.org:3880/api/v1 --tokenclient surf --create
dcache-sync status ~/dCache                 # dry run: what would happen
dcache-sync sync ~/dCache                   # one round
dcache-sync watch ~/dCache                  # keep syncing
```

Authentication is whatever ADA supports (`--tokenfile`, `--tokenclient`
for oidc-agent, `--netrc`, `--proxy`), or ADA's own configuration when
none is given. dcache-sync stores only *how* to authenticate, never the
token. For `watch`, oidc-agent is the best choice: ADA gets a fresh
token for every request. With a macaroon or token file, dcache-sync stops
with a clear message when it expires.

The settings live in `<folder>/.dcache-sync/config.json` (safety limits,
ignore patterns, poll intervals, optional remote trash folder).

## How it works

**Scanning.** Remote: one REST call per directory
(`namespace/<dir>?children=true&checksum=true&locality=true`) returns
every child with size, mtime, PNFS ID, locality and checksums, straight
from dCache's database. Local: a directory walk; Adler32 checksums are
cached in SQLite on (size, mtime, inode), so only changed files are
read.

**Deciding (three-way).** For every path dcache-sync compares local-now,
remote-now and the *base*: what both sides were after the last sync.
That tells which side changed, so a file missing on one side is
correctly a deletion or a new file. Remote change detection uses the
PNFS ID: dCache files are write-once, so the same PNFS ID means the
same content, and a move keeps it. That makes remote renames exact.
Local renames are recognised by checksum. Both become a cheap move
instead of delete + transfer.

**Change notification (watch mode).** Local: watchdog (inotify / FSEvents
/ ReadDirectoryChangesW), or a 30 s scan without it. Remote: dCache
storage events. They are per directory, so dcache-sync subscribes to every
directory and follows new ones. An event makes dcache-sync re-list only that
directory. If events can't be set up (disabled, subscription limit,
repeated failures) dcache-sync warns and falls back to a full scan every
`poll_interval` seconds. A full scan also runs every
`full_scan_interval` as a safety net.

## Safety

* **Never overwrite, never lose a version.** Changed on both sides →
  the local version is renamed `name (conflict <date> <host>).ext`, and
  both are synced. A deletion never wins over a modification.
* **Last-moment checks.** Right before each destructive step dcache-sync
  checks that the file is still what the scan saw (local: size+mtime;
  remote: PNFS ID). If not, the step is postponed to the next round.
* **Atomic transfers.** Uploads go to `.dcache-sync-up-*` in the same dCache
  directory, are checked against the local checksum, then moved into
  place. Downloads go to `.dcache-sync/tmp`, are checked against dCache's
  checksum, then moved into place.
* **Mass-delete guard.** A round that would delete more than 50 files,
  or more than 30% of all files, is refused until you run
  `dcache-sync sync --allow-mass-delete`.
* **Missing ≠ deleted.** A missing local folder (e.g. an unmounted disk),
  a missing remote folder, or a directory that can't be listed (network,
  permissions) is never read as "everything deleted".
* **Local deletions go to `.dcache-sync/trash/<date>/`.** In dCache you can
  set `remote_trash` to a folder outside the synced one.
* **Tape.** Files that are only on tape (NEARLINE) are never downloaded,
  so dcache-sync never triggers staging one file at a time. They are reported
  as skipped. Stage them in bulk with `ada-cli stage` to sync them.
* **Files still being written** (modified in the last 2 s locally, or
  without a checksum yet in dCache) are left for the next round.
* **Names this OS can't store** (Windows-illegal characters; paths that
  differ only in case on macOS/Windows) are skipped with a warning.

## Known limitations

* Replacing a file in dCache is delete + move, because dCache files
  can't be overwritten. For a moment the file is absent on the server.
* Transfers are sequential, with no bandwidth limit and no selective
  sync yet.
* No tray icon or installers yet. The engine has no GUI dependencies, so
  a `pystray` front end and PyInstaller builds can be added on top.
* A local file that is open on Windows can't be replaced. The download
  is retried next round.

## To verify on a real dCache

1. The directory listing includes checksums for all children (expected).
2. Subscribing with only `{"path": ...}` gives all inotify events, and
   what the per-channel subscription limit is.
3. Channel lifetime: dcache-sync reuses its channel and recreates it when it
   has expired. Check that this behaves well across a laptop sleep.
4. A file being uploaded shows up without a checksum (dcache-sync relies on
   that to leave it alone).
5. `mv` of a freshly uploaded `.dcache-sync-up-*` file onto the real name.

## Wishes for Ada

Things found while building on dcache-pyclient 1.1.2. dcache-sync works
around each of them, but they would be better fixed in Ada.

1. **Event type is overwritten.** `EventService._stream_events` builds
   `{"event": event_type, "id": ..., **event_data}`. inotify data has its
   own `"event"` key (`{name, mask, cookie}`), so `"inotify"` is replaced
   by that dict. Suggest nesting the data, e.g. `{"type":..., "id":...,
   "data": {...}}`, or returning `SSEEvent` objects (the model exists).
2. **`subscribe(recursive=True)` doesn't recurse.** It only sets a
   `flags` field, while the bash ADA subscribes every subdirectory and
   follows new ones (`IN_CREATE,IN_ISDIR`).
3. **Checksums for a directory cost one API call per file.**
   `ChecksumService.get` lists the directory, then queries each file. A
   single `children=true&checksum=true` call returns them all. A public
   method for "list a directory with all details" (size, mtime, PNFS ID,
   locality, checksums) would let dcache-sync drop its use of `client._api`.
4. **Events are not public yet** (`AdaClient` has no event methods).
   dcache-sync uses `_get_or_create_channel`, `_add_subscription` and
   `_stream_events`. `_add_subscription` also doesn't return the
   subscription URL, which is needed to map events to directories.
5. **Per-file overhead in `upload`/`download`.** Each call does several
   namespace lookups and discovers the WebDAV door again. An option to
   reuse a door / `WebdavClient` would help bulk transfers. dcache-sync uses
   `WebdavClient` directly with one door.
6. Minor: `NamespaceService.mkdir` catches `(AdaNotFoundError, Exception)`,
   which also hides network and auth errors.

## Development

```
python3 -m venv .venv && .venv/bin/pip install -e ../dcache-pyclient -e '.[watch]' pytest flake8
.venv/bin/pytest           # 28 tests, no network
```

Layout: `planner.py` (pure three-way logic), `executor.py` (careful
execution), `localfs.py`, `remote.py` (`Remote` interface + `AdaRemote`),
`state.py` (SQLite), `watch.py`, `cli.py`.
