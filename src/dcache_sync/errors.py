"""What an error means for the sync: wait, try again, stop, or go on."""

from __future__ import annotations

import errno
from enum import Enum


class Kind(Enum):
    OFFLINE = "offline"        # dCache can't be reached: wait for it
    TEMPORARY = "temporary"    # may work for this file in a while
    FULL = "full"              # local disk, quota or pools are full
    AUTH = "auth"              # credentials are rejected or expired
    OTHER = "other"            # a problem with this one file


class ServerUnavailable(Exception):
    """dCache can't be reached, or everything we ask of it fails."""


class Stopped(Exception):
    """The user interface asked to stop or pause."""


class StorageFull(Exception):
    """There is no space left, locally or in dCache."""


def classify(exc: BaseException) -> Kind:
    """Decide what kind of problem an exception is. Ada sometimes wraps an
    error in another one, so the causes are looked at too."""
    seen = set()
    error: BaseException | None = exc
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        kind = _classify_one(error)
        if kind is not Kind.OTHER:
            return kind
        error = error.__cause__
    return Kind.OTHER


def _classify_one(exc: BaseException) -> Kind:
    import httpx
    from ada.exceptions import AdaAPIAddressError, AdaAuthenticationError, AdaAuthError

    if isinstance(exc, ServerUnavailable):
        return Kind.OFFLINE
    if isinstance(exc, AdaAPIAddressError) and exc.status_code:
        # Something else answered, e.g. a web server in front of dCache.
        return Kind.OFFLINE
    if isinstance(exc, StorageFull):
        return Kind.FULL
    if isinstance(exc, (AdaAuthError, AdaAuthenticationError)):
        return Kind.AUTH
    if isinstance(exc, (httpx.TransportError, ConnectionError)):
        return Kind.OFFLINE
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return Kind.FULL
    status = getattr(exc, "status_code", 0)
    if status in (502, 503, 504):
        return Kind.OFFLINE
    if status == 507:
        # The first is what dCache's WebDAV door says when pools are too busy.
        return Kind.TEMPORARY if "unable to ready file" in str(exc).lower() else Kind.FULL
    if status in (408, 429) or status >= 500:
        return Kind.TEMPORARY
    return Kind.OTHER
