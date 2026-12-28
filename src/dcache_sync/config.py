"""Per-folder configuration, kept in ``<local root>/.dcache-sync/config.json``.

Credentials themselves are never stored here, only *how* to get them
(a token file, an oidc-agent account or a netrc file), which is
passed on to :class:`ada.AdaClient`.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

META_DIR = ".dcache-sync"
CONFIG_FILE = "config.json"

#: The trash in the dCache folder. OWN_FILES covers it, also in older versions.
TRASH = ".dcache-sync-trash"

#: Never synced, whatever ``ignore`` says.
OWN_FILES = [
    ".dcache-sync",          # our own metadata
    ".dcache-sync-*",        # temporary uploads and the trash, on both sides
    "*.dcache-sync-part",
]

DEFAULT_IGNORE = [
    *OWN_FILES,
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
    "~$*",              # MS Office lock files
    ".~lock.*#",        # LibreOffice lock files
    "*.swp",
    "*~",
]


@dataclass
class Config:
    #: Absolute dCache path of the remote folder, e.g. ``/pnfs/.../home/homer/dcache-sync``.
    remote_root: str
    #: dCache REST API URL. None: use Ada's own configuration (ada.conf, $ada_api).
    api: Optional[str] = None
    #: Authentication, passed on to AdaClient. At most one should be set;
    #: when none is set, Ada's own configuration decides.
    tokenfile: Optional[str] = None
    tokenclient: Optional[str] = None
    netrc: Optional[str] = None
    #: WebDAV door URL. None: let Ada find one.
    webdav_door: Optional[str] = None

    ignore: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE))

    #: Refuse a sync round that would delete more files than this...
    max_deletes: int = 50
    #: ...or more than this fraction of all synced files (if there are
    #: at least 20). Override once with ``dcache-sync sync --allow-mass-delete``.
    max_delete_fraction: float = 0.3

    #: Number of dCache API requests to send at the same time, for listing
    #: and making directories, and subscribing to events.
    api_concurrency: int = 8
    #: Number of files to upload or download at the same time: large ones, and
    #: small ones (up to 1 MB). With those, most of the time goes to waiting for
    #: dCache. There are never more transfers in total than the highest of these.
    transfers: int = 4
    small_transfers: int = 8
    #: Highest speed for all transfers together, in kB/s (1 kB is 1000 bytes).
    #: 0 is no limit; anything else is at least 10. Only for the commands: the
    #: window has its own setting, for all folders together.
    upload_limit: int = 0
    download_limit: int = 0
    #: Give up on a transfer when the server sends nothing for this many
    #: seconds. After an upload, large files get more time.
    stall_timeout: float = 900
    #: ``sync`` waits at most this many seconds when dCache can't be reached
    #: (``watch`` waits as long as it takes).
    max_outage: float = 12 * 3600
    #: Log the progress of long work every this many seconds (0: never). In the
    #: first minute it's every 10 seconds.
    progress_interval: float = 60

    #: Use dCache storage events to notice remote changes.
    use_events: bool = True
    #: Full remote scan interval in seconds when events are not available.
    poll_interval: int = 300
    #: Full remote scan interval in seconds as a safety net when events work.
    full_scan_interval: int = 3600
    #: Wait this many seconds after a local change before syncing, so a
    #: burst of changes (e.g. saving or unpacking) is handled at once.
    debounce: float = 3.0
    #: Local files modified less than this many seconds ago are left
    #: for the next round: they may still be being written.
    settle_time: float = 2.0

    #: Move files that would be deleted in dCache to a trash folder there. That
    #: also goes for the old version of a file that has changed.
    use_remote_trash: bool = True
    #: Another trash folder: a dCache path outside remote_root. None: the folder
    #: ``.dcache-sync-trash`` in remote_root.
    remote_trash: Optional[str] = None

    @property
    def trash_folder(self) -> Optional[str]:
        """The trash folder in dCache, if it is used."""
        if not self.use_remote_trash:
            return None
        return self.remote_trash or f"{self.remote_root.rstrip('/')}/{TRASH}"

    # ---- loading and saving ----

    @staticmethod
    def path_for(local_root: Path) -> Path:
        return local_root / META_DIR / CONFIG_FILE

    @classmethod
    def load(cls, local_root: Path) -> "Config":
        path = cls.path_for(local_root)
        if not path.is_file():
            raise FileNotFoundError(
                f"'{local_root}' is not a dcache-sync folder (no {META_DIR}/{CONFIG_FILE}). "
                f"Set it up with: dcache-sync init '{local_root}' <dCache path>"
            )
        data = json.loads(path.read_text(encoding="utf-8"))
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in known})

    def save(self, local_root: Path) -> None:
        path = self.path_for(local_root)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def ada_kwargs(self) -> dict:
        """Keyword arguments for :class:`ada.AdaClient`."""
        kwargs = {}
        for key in ("api", "tokenfile", "tokenclient", "netrc"):
            value = getattr(self, key)
            if value is not None:
                kwargs[key] = value
        return kwargs
