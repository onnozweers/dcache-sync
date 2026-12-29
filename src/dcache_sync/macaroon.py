"""Logging in with a token from a file, usually a macaroon.

A macaroon can come from someone else, e.g. a data manager, who decides what it
allows. It expires, and only they can give a new one. So the file is read again
when it changes, and a macaroon that doesn't fit is refused before it is used.
"""

from __future__ import annotations

import base64
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ada.auth import MIN_VALID_TIME, TokenFileAuth, read_token_text
from ada.exceptions import AdaAuthError, AdaSecurityError

logger = logging.getLogger(__name__)

#: What syncing needs. (READ_METADATA is always included in these.)
NEEDED = ("DOWNLOAD", "UPLOAD", "DELETE", "MANAGE", "LIST")
DAY = 24 * 3600
#: A file with a token is not larger than this.
MAX_FILE = 1_000_000


class LoginProblem(AdaAuthError):
    """The token can't be used; the message is for the user."""


@dataclass(frozen=True)
class Macaroon:
    #: As this macaroon sees them: with a root (``--chroot``), paths start there.
    path: str = "/"
    root: str = "/"
    #: None: everything.
    activities: Optional[frozenset[str]] = None
    #: Unix time.
    expires: Optional[float] = None

    def covers(self, folder: str) -> bool:
        return _inside(folder, self.path)

    @property
    def expiry_text(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(self.expires))


def _join(base: str, path: str) -> str:
    return "/" + "/".join(p for p in f"{base}/{path}".split("/") if p)


def _inside(path: str, folder: str) -> bool:
    return folder == "/" or path == folder or path.startswith(folder + "/")


def parse(token: str) -> Optional[Macaroon]:
    """What a macaroon allows, or None if the token is something else.

    Anyone can add restrictions to a macaroon, so each kind may be there more
    than once, and they all apply.
    """
    token = token.strip()
    try:
        data = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except ValueError:
        return None
    # Each part starts with its length, in 4 hexadecimal digits.
    parts = []
    while data:
        try:
            size = int(data[:4], 16)
        except ValueError:
            return None
        if not 4 < size <= len(data):
            return None
        parts.append(data[4:size].rstrip(b"\n"))
        data = data[size:]
    if not parts or not parts[0].startswith(b"location "):
        return None

    path, root, activities, expires = "/", "/", None, None
    for part in parts:
        if not part.startswith(b"cid "):
            continue
        key, _, value = part[4:].decode("utf-8", "replace").partition(":")
        if key == "path":
            path = _join(path, value)
        elif key == "root":
            root, inner = _join(root, value), _join("/", value)
            path = _join("/", path[len(inner):]) if _inside(path, inner) else "/"
        elif key == "activity":
            found = frozenset(a.strip().upper() for a in value.split(","))
            activities = found if activities is None else activities & found
        elif key == "before":
            try:
                # Python can't read the nanoseconds.
                moment = datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")
            except ValueError:
                raise LoginProblem(f"The macaroon has an unknown expiry time: {value}") from None
            found = moment.replace(tzinfo=timezone.utc).timestamp()
            expires = found if expires is None else min(expires, found)
    return Macaroon(path, root, activities, expires)


def check(token: str, *folders: str) -> None:
    """Raise LoginProblem if a macaroon can't be used to sync these folders."""
    macaroon = parse(token)
    if macaroon is None:
        return
    if macaroon.activities is not None:
        missing = [a for a in NEEDED if a not in macaroon.activities]
        if missing:
            raise LoginProblem(
                f"The macaroon doesn't allow {', '.join(missing)}, and syncing needs that. "
                "Ask for a new macaroon.")
    for folder in folders:
        if macaroon.root != "/" and _inside(folder, macaroon.root):
            # dCache's REST API accepts this path, but its WebDAV door would put
            # the files in <root>/<folder>.
            inner = _join("/", folder[len(macaroon.root):])
            raise LoginProblem(f"With this macaroon, the dCache folder '{folder}' is called "
                               f"'{inner}'. Use that name, or ask for a macaroon "
                               "without chroot.")
        if macaroon.covers(folder):
            continue
        raise LoginProblem(f"The macaroon is for the dCache folder '{macaroon.path}', "
                           f"so it can't be used for '{folder}'.")


def check_expiry(token: str, source: str = "") -> None:
    """``source`` is the file it's in, if any."""
    macaroon = parse(token)
    if macaroon is None or macaroon.expires is None:
        return
    left = macaroon.expires - time.time()
    if left <= MIN_VALID_TIME:
        verb = "expired" if left <= 0 else "expires"
        text = f"{verb} on {macaroon.expiry_text}. Ask for a new one"
        raise LoginProblem(f"The macaroon in '{source}' {text}, and put it in that file."
                           if source else f"This macaroon {text}.")


def warning(expires: float, saved: float, now: float) -> int:
    """How urgent it is to ask for a new macaroon: 0 (not), 1 or 2. ``saved`` is
    since when we have it, because a macaroon doesn't say when it was made."""
    left, lifetime = expires - now, expires - saved
    if left <= DAY and lifetime > 2 * DAY:
        return 2
    return 1 if left <= min(7 * DAY, lifetime / 2) else 0


# ---- files ----

def signature(path: str) -> Optional[tuple]:
    """Changes when the file changes. None if there is no file."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def load(path: str) -> Optional[Macaroon]:
    """The macaroon in a file, or None if there is none."""
    path = os.path.expanduser(path)
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > MAX_FILE:
            return None
        text = Path(path).read_text(encoding="utf-8")
        return parse(read_token_text(text, f"file '{path}'", links=False).token)
    except (OSError, UnicodeDecodeError, AdaAuthError):
        return None


def find(text: str) -> str:
    """The macaroon in a text that was pasted: the macaroon itself (perhaps
    broken into lines), a token file, or a link with it."""
    found = ["".join(text.split())]
    try:
        found.insert(0, read_token_text(text, "this text", "macaroon").token)
    except AdaAuthError:
        pass
    for token in found:
        if parse(token) is not None:
            return token
    raise LoginProblem("This is not a macaroon. Maybe a part of it is missing.")


def save(path: str, token: str) -> None:
    """Put a macaroon in a file that only this user can read. In a file in
    rclone's format, the other settings are kept."""
    target = Path(os.path.realpath(os.path.expanduser(path)))
    text = token + "\n"
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    for i, line in enumerate(lines):
        if line.strip().startswith("bearer_token") and "=" in line:
            lines[i] = f"bearer_token = {token}"
            text = "\n".join(lines) + "\n"
            break
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".macaroon-")     # mode 600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, target)
    except BaseException:
        os.unlink(tmp)
        raise


class TokenFile(TokenFileAuth):
    """Like Ada's, but reads the file again when it changes, and refuses a
    macaroon that doesn't fit. Threads may share it."""

    def __init__(self, tokenfile: str) -> None:
        self._lock = threading.Lock()
        self._folders: tuple[str, ...] = ()
        self._problem = ""
        # Before reading, so that a change in between is noticed.
        self._seen = signature(os.path.expanduser(tokenfile))
        super().__init__(tokenfile)

    def changed(self) -> bool:
        """Whether there is something new in the file, that wasn't used yet."""
        return signature(self.tokenfile) not in (None, self._seen)

    def require(self, *folders: str) -> None:
        """From now on, only accept macaroons to sync these dCache folders with."""
        with self._lock:
            if folders != self._folders:
                self._folders = folders
                self._check()

    def _check(self) -> None:
        self._problem = ""
        if self._folders:
            try:
                check(self.token, *self._folders)
            except LoginProblem as exc:
                self._problem = str(exc)

    def _refresh(self) -> None:
        with self._lock:
            seen = signature(self.tokenfile)
            # Without a file, go on with the token we have: it may still work.
            if seen is not None and seen != self._seen:
                self._read(seen)
            if self._problem:
                raise LoginProblem(self._problem)

    def _read(self, seen: tuple) -> None:
        try:
            text = Path(self.tokenfile).read_text(encoding="utf-8")
            token = read_token_text(text, f"file '{self.tokenfile}'", links=False,
                                    check_permissions=self.tokenfile).token
        except FileNotFoundError:
            return
        except AdaAuthError as exc:
            self._seen = seen                    # it's probably being written
            logger.info("Still using the old token. %s", exc)
            return
        except (AdaSecurityError, OSError, UnicodeDecodeError) as exc:
            self._seen, self._problem = seen, str(exc)
            return
        self._seen = seen
        if token != self.token:
            logger.info("Using the new token in '%s'.", self.tokenfile)
            self.token = token
        self._check()

    def headers(self) -> dict[str, str]:
        self._refresh()
        return super().headers()

    def validate(self, command: Optional[str] = None) -> None:
        self._refresh()
        check_expiry(self.token, self.tokenfile)
        super().validate(command)
