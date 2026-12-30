# dcache-sync

Two-way sync between a local folder and a folder in dCache, without a
Nextcloud (or any other) server in between. dcache-sync talks to the dCache
REST API and a WebDAV door directly, through
[ADA (dcache-pyclient)](https://github.com/sara-nl/dcache-pyclient).

![The Status tab: one folder is up to date, another one is being downloaded](docs/status-tab.png)

* Works in the background, with a window and a tray icon, or from the command line.
* Uploads and downloads only what has changed. Renaming a file doesn't transfer it again.
* Notices changes on both sides, mostly within seconds.
* Is careful with your data: it verifies checksums, keeps both versions after a conflict,
  and asks before it deletes many files.
* Logs in with oidc-agent, a macaroon, or a user name and password (`.netrc`).
* Goes on by itself after the network or dCache was away.

**Status: prototype.** dcache-sync is tested against real dCache systems: during
development against a live test server that runs a snapshot of dCache's `master`
branch, and regularly against a production dCache that runs version 11.2, the current
golden release. About 500 GB was synced with the latter. See "Checked on a real dCache"
below. There are also automated tests, which need no dCache: they use an in-memory
stand-in and imitated API responses. dcache-sync is not yet in daily use.

**Please test dcache-sync thoroughly before you use it with production data.** See
[Safety](#safety).

## Installation

### With a window

For Linux Mint 21 or newer, Ubuntu 22.04 or newer, and similar systems (Python
3.10 or newer). First, what the window needs from the system; without the last
packages it can't start on most desktops:

```
sudo apt install git python3-venv libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 \
       libxcb-xkb1 libxkbcommon-x11-0
```

Then dcache-sync itself, only for you. This also installs ADA (dcache-pyclient):

```
python3 -m venv ~/.local/share/dcache-sync
~/.local/share/dcache-sync/bin/pip install --force-reinstall \
       "dcache-sync[gui] @ git+https://github.com/onnozweers/dcache-sync.git"
~/.local/share/dcache-sync/bin/dcache-sync-gui --add-to-menu
```

Now you can start dcache-sync from the menu with applications. Choose "Add
folder", and to start it when you log in, see the Settings tab. For oidc-agent,
use `[gui,oidc-agent]`.

To update, run the same `pip install` command, and start dcache-sync again. To uninstall it:

```
~/.local/share/dcache-sync/bin/dcache-sync-gui --remove-from-menu
rm -r ~/.local/share/dcache-sync
```

### Only the commands

You need Python 3.9 or newer and `git`. (On Debian and Ubuntu:
`sudo apt install git python3-venv`.)

```
python3 -m venv ~/.local/share/dcache-sync
~/.local/share/dcache-sync/bin/pip install --force-reinstall \
       "dcache-sync[watch] @ git+https://github.com/onnozweers/dcache-sync.git"
mkdir -p ~/.local/bin
ln -s ~/.local/share/dcache-sync/bin/dcache-sync ~/.local/bin/
```

If the command `dcache-sync` is not found, log in again: `~/.local/bin` is
usually added to your `PATH` then. `[watch]` adds `watchdog`, which notices
local changes at once; without it, `watch` scans the local folder every 30 s.
For `--tokenclient`, use `[watch,oidc-agent]`.

To update, run the same `pip install` command. Without `--force-reinstall`, pip
keeps an older dcache-sync that has the same version number. To uninstall it:

```
rm ~/.local/bin/dcache-sync
rm -r ~/.local/share/dcache-sync
```

### Which version

`dcache-sync --version` shows for example `0.3.1 (8838bae)`: the number, and the
commit on GitHub. You also find it at the top of the Settings tab, and in the log
at every start.

## Usage

### The window

Start it from the menu, or with `dcache-sync-gui`.

"Add folder" sets up a folder, like `init`, and shows what the first sync will do
before it starts. "Browse" looks for the folder in dCache, starting in your home
directory there. You can have several folders. A folder that was set up in the terminal
can be added too: `dcache-sync-gui ~/dCache`.

The Activity tab shows what was synced, and what could not be synced and why. You
get a notification for a conflict, a rejected login, a full disk or quota, and
when many files would be deleted; then you can delete or restore them. When a problem
is over, its notification disappears. The log is also kept in
`~/.local/state/dcache-sync/gui.log`.

The window does the same as `watch`, so don't run both. Syncing goes on when you close the
window, and stops when you choose Quit in the menu of the tray icon. On GNOME, a
tray icon needs an extension like AppIndicator (Ubuntu has it already); without
it, closing the window quits the program.

When a folder is up to date, the Status tab shows how many files and folders are
synced, and their total size. Skipped files are not included.

It also shows about how much space is available in dCache, and what limits it: your
quota, the group quota, or the poolgroup that the folder writes to. Point at it with the
mouse to see them all. `dcache-sync status` shows the tightest limit too.

* dCache measures the use of quotas every 12 hours by default, so that number lags behind.
* If the folder writes to several poolgroups, the one with the most space counts.
  Subfolders that write to another poolgroup, and space tokens, are not taken into account.

### The commands

```
dcache-sync init ~/dCache /pnfs/example.org/data/users/homer/sync \
       --api https://dcache.example.org:3880/api/v1 --tokenclient surf --create
dcache-sync status ~/dCache                 # dry run: what would happen
dcache-sync sync ~/dCache                   # one round
dcache-sync watch ~/dCache                  # keep syncing
dcache-sync trash ~/dCache                  # what is in the trash; also restores files
```

### Logging in

In the window, you choose how to log in when you add a folder. `dcache-sync init` has
options for it: `--tokenclient` (oidc-agent), `--tokenfile` (a macaroon or another token)
and `--netrc`. Without these, it does what ADA's own configuration says. dcache-sync
stores only *how* to log in, never the token (except a macaroon that you paste in the
window).

**oidc-agent.** Tokens are renewed automatically. If dCache refuses a token, dcache-sync
asks for a new one, and only tells you if that is refused too. dcache-sync starts
oidc-agent if it isn't running. (With another way to log in, it doesn't.) If the account
is not loaded, for instance after a restart of the computer, oidc-agent asks for its
password (this needs the package `oidc-agent-desktop`). It asks once; if you cancel that,
click "Log in…" in the window when you are ready, or load the account in a terminal
(see below). While oidc-agent waits for the password, syncing waits too; the Status tab
says so after half a minute.

    eval $(oidc-agent-service use)
    oidc-add myaccount

To set up oidc-agent, do this once. `oidc-agent-desktop` is for the window that asks for
the password:

    sudo apt install oidc-agent oidc-agent-desktop
    eval $(oidc-agent-service use)
    oidc-gen --iss=https://login.example.org/ \
        --scope="openid profile offline_access wlcg.groups storage.read:/ storage.create:/ storage.modify:/" \
        myaccount

* `--iss` is the address of the token provider. Ask the administrators of your dCache or
  your project for it, and which scopes you need. The scopes above worked with a provider
  for WLCG tokens; others may have different ones.
* You choose the name (`myaccount`), and fill it in when you add a folder.
* `oidc-gen` lets you log in with your browser. Without a browser, add `--flow=device`:
  then you get a link and a code to use on another device.
* Then it asks for a new password, to encrypt the account on your computer. That is the
  password that oidc-agent asks for later.

To check it: `oidc-add -l` shows your accounts, and
`oidc-token myaccount > /dev/null && echo OK` whether you get a token.

**Macaroon.** If you don't have an account, a data manager who has one can give you a
macaroon for a folder that exists already:

    ada-cli --netrc --api https://dcache.example.org:3880/api/v1 \
        getmacaroon /pnfs/example.org/data/project/homer \
        --permissions DOWNLOAD,UPLOAD,DELETE,MANAGE,LIST \
        --duration 7d --ip 192.0.2.0/24 --output tokenfile tokenfile_homer

* All these permissions are needed.
* A macaroon can't be renewed, only replaced by a new one. How long it can be
  valid depends on the dCache: by default at most 7 days.
* `--ip` is where the macaroon will be used, not where it is made. If ADA has a
  default for it (`macaroon_ip`), that may be the wrong address. A laptop that
  moves between networks needs a range that includes them all.
* With `--chroot`, the folder is called `/` in dcache-sync.

Send the file (`tokenfile_homer.conf`) through a private channel, because anyone who
has it can use it, together with the address of the API. In the window, choose "Macaroon
or other token in a file", and paste the macaroon or choose the file. Or use
`--tokenfile tokenfile_homer.conf` (`chmod 600` it first).

The Status tab shows until when the macaroon is valid. The window warns a week and a
day before it expires (or halfway, if it is valid for less than two weeks), so that
you can ask for a new one in time. When it has expired, syncing waits. Paste the new
one in the Status tab, or put it in the same file, and syncing goes on within seconds;
no restart is needed. dcache-sync refuses a macaroon that doesn't fit the folder,
before using it. A pasted macaroon is kept in `~/.config/dcache-sync/macaroons`, in a
file that only you can read.

### The trash

What dcache-sync deletes in dCache is moved to a hidden folder `.dcache-sync-trash` in the
synced dCache folder, which is not synced itself. It is never emptied automatically, and
**it counts for your quota**: deleting files doesn't free any space until you empty the
trash. The Status tab shows how much is in there. If you change the trash with another
client, the Status tab shows that within about an hour, or when you open the trash window.
The trash on your computer takes space there.

* In the window, click on "… in the trash" in the Status tab, or choose "Trash…" in the
  "More" menu of a folder. It lists the files on both sides. Select files to restore them,
  or to delete them permanently. Without a selection, you can empty the trash.
* In a terminal, `dcache-sync trash ~/dCache --list` shows the files, `--restore PATH` puts
  a file or a whole folder back, and `--empty` deletes everything in the trash permanently.

A restored file goes back to its old place, and is then synced to the other side. If there
is another file by now, it gets a name like `report (restored 2026-12-28).docx`; nothing is
overwritten.

In the Settings tab you can choose another trash folder in dCache, outside the synced one
(`remote_trash` in `config.json`). dcache-sync never empties that. You can also turn it off
(`use_remote_trash`); then files are deleted from dCache immediately, which can't be undone.

### Speed and other settings

You can limit the speed of uploads and downloads. In the window (Settings tab),
all folders share the limit, and a change works at once. The commands use
`upload_limit` and `download_limit` in `config.json` of the folder instead, in kB/s.

The other settings are in `<folder>/.dcache-sync/config.json`: safety limits, ignore
patterns, poll intervals and the trash folder in dCache. The Settings tab has
the most important ones. [`config.py`](src/dcache_sync/config.py) explains them all.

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

**Outages.** Being offline is normal: a laptop on the road, or dCache down for
maintenance. When dCache can't be reached, nothing is tried file by file; a
small request every 10 seconds to 5 minutes finds out when it is back. Then
everything is scanned again before syncing goes on. `watch` waits as long as it
takes, and tries at once after a local change or after the computer has slept.
`sync` gives up after 12 hours (`max_outage` in `config.json`).

* An error for one file that may be temporary: tried again after 10 s, 1 min and
  5 min (`watch`: after 10 s, and then in a next round). Other files go on.
* Local disk, quota or pools full: `sync` stops, `watch` tries every 15 minutes.
* Credentials rejected: with oidc-agent, a new token is tried first. If that is
  rejected too, `sync` stops, and `watch` tries every 5 minutes.

**One at a time.** `sync` and `watch` lock the folder, so a second one on the
same computer stops at once. The lock disappears with the process, also after a
crash. Several computers can sync with the same dCache folder.

## Safety

Please test dcache-sync thoroughly before you use it with production data:

* Start with a test folder, or with a copy of your data.
* Look at what the first sync will do: `dcache-sync status` shows it without changing
  anything, and so does the window when you add a folder.
* A sync is not a backup: what you delete on one side is deleted on the other side too.
  You can get it back from [the trash](#the-trash), until that is emptied.

What dcache-sync does to protect your data:

* **Never overwrite, never lose a version.** Changed on both sides →
  the local version is renamed `name (conflict <date> <host>).ext`, and
  both are synced. A deletion never wins over a modification.
* **Last-moment checks.** Right before each destructive step dcache-sync
  checks that the file is still what the scan saw (local: size+mtime;
  remote: PNFS ID). If not, the step is postponed to the next round.
  Before each download it also checks that the file is still on disk, not
  only on tape.
* **Atomic transfers.** Uploads go to `.dcache-sync-up-*` in the same dCache
  directory, are checked against the local checksum, then moved into
  place. Downloads go to `.dcache-sync/tmp`, are checked against dCache's
  checksum, then moved into place.
* **Mass-delete guard.** A round that would delete more than 50 files,
  or more than 30% of all files (if there are at least 20), is refused. The window
  asks whether to delete or restore them; in a terminal, run
  `dcache-sync sync --allow-mass-delete` to delete them.

  ![Many files would be deleted: buttons to show, restore or delete them](docs/many-deletions.png)

* **Missing ≠ deleted.** A missing local folder (e.g. an unmounted disk),
  a missing remote folder, or a directory that can't be listed (network,
  permissions) is never read as "everything deleted".
* **There is a trash on both sides.** Files that dcache-sync deletes are moved to
  `.dcache-sync-trash/<date>/` in the dCache folder, or to `.dcache-sync/trash/<date>/`
  in the local folder. The same goes for the old version in dCache of a file that you
  changed. You can restore them; see [The trash](#the-trash).
* **Tape.** Files that are only on tape (NEARLINE) are never downloaded,
  so dcache-sync never triggers staging one file at a time. They are reported
  as skipped: `status` and `dcache-sync -v sync` list them all, `sync` and
  `watch` give a short summary. Stage them in bulk with `ada-cli stage` to sync them.
* **Files still being written** (locally: modified in the last 2 s, or while
  dcache-sync reads them; in dCache: without a checksum yet) are left for the next round.
* **Names this OS can't store** (Windows-illegal characters; paths that
  differ only in case on macOS/Windows) are skipped with a warning.

## Known limitations

* Replacing a file in dCache is delete + move, because dCache files
  can't be overwritten. For a moment the file is absent on the server.
* No selective sync yet.
* A file keeps its modification time (in whole seconds), but only if version 0.6.5 or later
  uploaded it. Before that, it got the time of the upload. If only the time of a file
  changes, that isn't synced. Folders don't keep their time.
* The commands show their progress as a log line every 10 seconds in the first
  minute, and then every minute (`progress_interval` in `config.json`).
* The remaining time is an estimate. It takes into account that a small file
  is also some work, but it is rough until some files have been transferred.
* A transfer is broken off when the server sends nothing for 15 minutes
  (`stall_timeout` in `config.json`), and then tried again. After an upload,
  large files get extra time, in case the pool reads the file again. A download
  that has begun is broken off after 2 minutes without data, for instance after the
  computer has slept.
* A connection is also given up when the server doesn't even confirm that it is still
  there, for 4 minutes during a transfer and 2.5 minutes for other requests: then it isn't
  busy, but the network is gone. (While sending, this only works on Linux.) A virtual
  machine can't notice that its host has slept, so there it takes that long before
  syncing goes on.
* When a pool has too many transfers, dCache lets new ones wait in a queue. dcache-sync waits
  too. By default, dCache itself gives up after 3 minutes (`webdav.mover.timeout`);
  then the transfer is tried again later.
* While there is such a queue in the poolgroup of the folder, dcache-sync does only one
  transfer at a time, so that it doesn't take places that others need. The folders in the
  window that use the same poolgroup share that one. It looks at the queue when a transfer
  hasn't started after 10 seconds, at most once per minute. When the queue is gone, it goes
  back to normal in a few minutes. Downloads may come from another poolgroup, which it
  doesn't look at. If dCache doesn't show its queues, a transfer that hasn't started after
  30 seconds counts as a queue. Separate `sync` and `watch` commands don't know about each
  other.
* dCache is a busy system, and may not answer a request. Small requests are tried again
  after 1 minute, and changes like renaming after 2.5 minutes, because dCache may still
  carry out the first one until then. Other files go on meanwhile.
* After `kill -9` or a power failure, the next `sync` or `watch` removes its own
  unfinished temporary files, in dCache (`.dcache-sync-up-*`) and locally. Those
  of other computers are left alone; if such a computer never comes back,
  remove them by hand.
* An interrupted upload starts again from the beginning, because a file in dCache can
  only be written in one go. Downloads of files of 10 MB and more continue where they
  were, and the checksum of the whole file is verified at the end.
* The window with the tray icon is new. It was tried on Linux Mint, and on Ubuntu
  with GNOME.
* A local file that is open on Windows can't be replaced. The download
  is retried next round.

## Checked on a real dCache

On a test server running a `master` snapshot, December 2026, mostly with a
netrc login:

* A directory listing includes the checksums of all children.
* Changes in dCache arrive within seconds. The subscription must say which
  events it wants (`flags`): by default dCache also reports reading, and
  dcache-sync's own listings would then trigger new listings forever.
* A tree of 2000 folders: one channel can hold a subscription for each. A full
  scan takes about 10 s and subscribing 23 s, with 8 requests at a time
  (`api_concurrency` in `config.json`). `watch` scans twice when it starts, so
  it takes about 45 s to settle. After that it only lists folders that change.
* A tree of 10,000 folders with 20,000 small files: uploading took 14 minutes, a full
  scan 65 s, and subscribing 4 minutes. Changes in dCache then arrived within seconds.
  Deleting 5000 files, restoring 1000 of them and emptying the trash went without
  errors. The test program used at most 320 MB of memory.
* The source code of dCache: about 4200 files in 1700 folders, 520 MB. Uploading,
  downloading, and restoring all files after they had been deleted.
* 1000 files of 10 kB, with 1, 4 or 8 transfers at a time: uploading took 322,
  55 and 31 s, downloading 262, 45 and 26 s. With files of 250 MB the network
  was the limit, at about 11 MB/s. So 8 files of up to 1 MB are transferred at a
  time (`small_transfers` in `config.json`), but only 4 larger ones
  (`transfers`), and never more than 8 in total.
* Making 190 folders in dCache took 33 s one at a time, and 4 s with 8 at a time
  (`api_concurrency`).
* Ctrl-C during large transfers stops at once, leaves no temporary files, and
  the next `sync` continues with the files that weren't finished.
* When the connection is cut during uploads, `sync` waits, continues when it is
  back, and leaves no temporary files. `watch` does the same, and its events
  work again afterwards. (Tried with a local proxy that was closed for some
  seconds. An outage of hours, 503, full storage and a login page were only
  tried with stand-ins.)
* After `kill -9` during uploads, dCache itself removes the partial files within
  3 seconds. Starting `sync` again at once also works.
* dCache computes checksums while it receives a file: after 300 MB it answered
  within 0.6 s. A pool can be set to read the file again
  (`csm set policy -onwrite=on`), which takes longer.
* While the pools allowed no transfers for more than 2 minutes, uploads and downloads
  waited in the queue, and were completed after that.
* While the two pools allowed one transfer each for a while, dcache-sync saw the queue after
  10 seconds and went from 8 transfers at a time to 1. When nothing was waiting any more, it
  went to 2 and a minute later to 4. All 50 files arrived. It asked for the queue 4 times in
  4 minutes. An ordinary user may see the queues, also with oidc-agent or a macaroon.
* A file that is still being uploaded has no checksum and locality `NONE`,
  so it is left alone.
* A channel expires 300 s after the last client disconnects (default; the
  maximum is a day) and then answers 404. dcache-sync makes a new channel,
  does a full scan and subscribes again. It listens before it subscribes, because
  subscribing to many folders may take longer than that. A user can have 128 channels.
* Files that are only on tape (locality `NEARLINE`) are skipped and stay on
  tape: nothing dcache-sync did caused staging, including renaming, deleting
  and a conflict. A synced file whose disk copy is purged doesn't count as
  changed. After `ada-cli stage`, dCache sends an `IN_ATTRIB` event when the
  file is on disk, and `watch` downloads it.
* Changing a synced file of 1 GB locally while its dCache copy was only on tape: the new
  version was uploaded, and the old one moved to the trash without staging it. Another
  computer, which had skipped the file until then, downloaded the new version.
* The trash in dCache, with a netrc login and with a macaroon for only the synced folder:
  160 deleted files in 160 folders were moved there in 5 s, and emptying it took 1 s.
  Restored files were back on the computer within seconds.
* With 15% of the answers to small requests thrown away on purpose, all files were still
  uploaded, and deleted files moved to the trash.
* When the connection died halfway a download of 80 MB, only the rest was downloaded again.
* dCache keeps the time of a file that is uploaded with the header `X-OC-Mtime`, also when
  the file is moved afterwards.
* Moving a freshly uploaded `.dcache-sync-up-*` file onto the real name works.
* `watch` with a macaroon, with and without `--chroot`: syncing both ways, events,
  and replacing the macaroon while it runs. An upload that was busy when the
  macaroon expired was completed. dCache still accepts a macaroon for some time
  (at least 20 s) after it expired; dcache-sync stops a minute before.
* `watch` with an oidc-agent account (4.2.6, DTEAM token): syncing both ways and
  events, also after nothing had happened until the token was expired.

On a production dCache, December 2026: about 500 GB, mostly files of about
1 GB, at 26 MB/s. That was probably the limit of the network connection: 2
transfers at a time were about as fast as 4. The computer was rebooted halfway,
and `sync` continued afterwards. Transfers that failed because the network cable
was unplugged were tried again at the end, and succeeded. The available space in the
Status tab, there that of a poolgroup, was right.

A laptop that slept for hours while `watch` was running: `watch` noticed it after
waking up, looked for changes, and followed the events of its 41 folders again
after 3 seconds.

A laptop that slept during a transfer of a large file: a download continued where it was,
and finished without errors. An upload started again from the beginning.

A laptop that slept for almost half an hour while a file was made in dCache: it downloaded
the file after waking up, and followed the events again after that.

Still to check:

1. Trees with many more than 10,000 folders or 20,000 files.
2. A file that is purged from disk between the scan and the download. (Only tested
   with the in-memory stand-in.)

## Wishes for Ada

Things found while building on dcache-pyclient, checked with version 1.3.0, and with
what was added to its `main` branch until 30 December 2026. dcache-sync
works around each of them, but they would be better fixed in Ada. Points 1, 2, 3
and 5 are about the event code, which `ada-cli` and `AdaClient` don't use
yet; [issue #35](https://github.com/sara-nl/dcache-pyclient/issues/35) is
about adding event commands.

1. **Creating an event channel always fails** ("no ID returned").
   `EventService._get_or_create_channel` looks for the ID in the response
   body, but dCache sends an empty body and puts the channel's URL in the
   `Location` header.
2. **Event type is overwritten.** `EventService._stream_events` builds
   `{"event": event_type, "id": ..., **event_data}`. inotify data has its
   own `"event"` key (`{name, mask, cookie}`), so `"inotify"` is replaced
   by that dict. Suggest nesting the data, e.g. `{"type":..., "id":...,
   "data": {...}}`, or returning `SSEEvent` objects (the model exists).
3. **`subscribe(recursive=True)` doesn't recurse.** It only sets a
   `flags` field (as a string, where dCache's schema wants a list), while
   the bash ADA subscribes every subdirectory and follows new ones (`IN_CREATE,IN_ISDIR`).
4. **No public method to list a directory with all details** (size, mtime,
   PNFS ID, locality, checksums) in one call. It would let dcache-sync drop
   its use of `client._api` for scanning. (For checksums alone, Ada does this
   since version 1.2.0.)
5. **Events are not public yet** (`AdaClient` has no event methods).
   dcache-sync uses `_state` and `_stream_events`, and creates channels and
   subscriptions itself. `_add_subscription` also doesn't return the
   subscription URL, which is needed to map events to directories.
6. **Per-file overhead in `upload`/`download`.** Each call does several
   namespace lookups and discovers the WebDAV door again. An option to
   reuse a door / `WebdavClient` would help bulk transfers. dcache-sync uses
   `WebdavClient` directly with one door. A way to follow (or slow down) the
   data stream would also help: to show progress, dcache-sync now puts a layer
   around the private `WebdavClient._client`. `download` can't continue an
   interrupted download either (HTTP `Range`), so dcache-sync does that itself. See
   [issue #138](https://github.com/sara-nl/dcache-pyclient/issues/138).
7. **Space and quotas.** `poolgroups_for_path` also returns poolgroups that are only
   for reading (the link has write preference 0). Solved after 1.3.0, with `writable=True`; see
   [issue #137](https://github.com/sara-nl/dcache-pyclient/issues/137). dcache-sync still
   looks at the links itself, as long as it also works with 1.3.0.
   `quota` looks at your primary group, but in a folder with the setgid bit, new files
   count for the group of the folder.
8. **No time limit for each request**, except for `get` and `whoami`. Ada waits 300 s for
   an answer, which is long for a small request. dcache-sync puts a layer around the
   private `DcacheAPI._client` to wait less long. See
   [issue #139](https://github.com/sara-nl/dcache-pyclient/issues/139).
9. **An upload doesn't wait for a mover.** While the pool has no free mover, the WebDAV door
   doesn't read the data. `WebdavClient` gives up when it can't send for 30 s
   (`SEND_TIMEOUT`), so an upload of more than some MB loses its place in the queue
   (tried with 50 MB). dCache itself waits 3 minutes by default. Solved after 1.3.0: it is
   240 s now, and `upload_stall_timeout` changes it. See
   [issue #156](https://github.com/sara-nl/dcache-pyclient/issues/156).
10. **The queues of a poolgroup.** There is no method for `poolgroups/<name>/queues`, which
    shows how many movers are running and waiting in each pool. dcache-sync asks for it
    through `client._api`. The numbers can be a minute old. (After 1.3.0, Ada does tell when
    a transfer has to wait, but it doesn't ask for the queues.)

## Development

With a clone of dcache-pyclient next to this one:

```
python3 -m venv .venv && .venv/bin/pip install -e ../dcache-pyclient -e '.[gui]' pytest flake8
.venv/bin/pytest           # 497 tests, no network
```

Layout: `gui/` (tray icon and window), `status.py` (what a user interface can show),
`progress.py` (progress messages), `planner.py` (pure three-way logic), `executor.py`
(careful execution), `localfs.py`, `remote.py` (`Remote` interface + `AdaRemote`),
`agent.py` (oidc-agent), `macaroon.py`, `space.py` (quotas and poolgroups), `movers.py`
(less at a time while dCache has a queue), `trash.py`, `state.py` (SQLite), `watch.py`, `cli.py`.

## License

[GPL-3.0](LICENSE)
