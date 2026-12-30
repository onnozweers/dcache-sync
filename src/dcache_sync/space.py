"""How much more fits in dCache: the user quota, the quota of the group and the
poolgroup that the files go to.

These are only indications. dCache measures the use of quotas a few times per day at
most (every 12 hours by default), and other users write to the same poolgroup.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Callable, Optional, TypeVar

from dcache_sync.status import Limit, Space

if TYPE_CHECKING:
    from dcache_sync.remote import AdaRemote

logger = logging.getLogger(__name__)

T = TypeVar("T")

SETGID = 0o2000
#: 401 and 403: not for us. 404: there is none. 503: there are no quotas at all.
NOT_KNOWN = (401, 403, 404, 503)


def optional(ask: Callable[[], T], statuses: tuple[int, ...] = NOT_KNOWN) -> Optional[T]:
    """None if this dCache doesn't have it, or doesn't tell us."""
    from ada.exceptions import AdaAPIError, AdaAuthenticationError

    try:
        return ask()
    except AdaAuthenticationError:
        return None
    except AdaAPIError as exc:
        if exc.status_code not in statuses:
            raise
        logger.debug("Not known: %s", exc)
        return None


def ask(remote: AdaRemote) -> Optional[Space]:
    """None if nothing is known. Raises an exception if dCache can't be asked now."""
    api = remote.api
    folder = remote._namespace("", optional="true")
    # Disk (replica) and tape (custodial) have their own limits.
    policy = str(folder.get("retentionPolicy") or "REPLICA").lower()
    limits = []

    def add_quota(kind: str, endpoint: str, **params: str) -> None:
        for quota in optional(lambda: api.get(endpoint, params=params)) or []:
            total = quota.get(f"{policy}Limit")
            if total is not None:
                limits.append(Limit(kind, max(0, total - quota.get(policy, 0)), total))

    add_quota("user", "quota/user", user="true")
    if (folder.get("mode") or 0) & SETGID and folder.get("group") is not None:
        add_quota("group", f"quota/group/{folder['group']}")       # new files get this group
    else:
        add_quota("group", "quota/group", user="true")
    pools = optional(lambda: _poolgroup(remote))
    if pools is not None:
        limits.append(pools)
    return Space(tuple(limits), policy == "custodial") if limits else None


def _poolgroup(remote: AdaRemote) -> Optional[Limit]:
    """If there are more, the one with the most space: they may share pools."""
    client = remote.client
    names = client.poolgroups_for_path(remote.root)
    # Ada also finds those that are only for reading.
    writable = {name for link in remote.api.get("links")
                if (link.get("preferences") or {}).get("write", 1) > 0
                for name in link.get("poolGroups") or []}
    names = [name for name in names if name in writable]
    found = [Limit("poolgroup" if len(names) == 1 else "poolgroups",
                   space.free + space.removable, space.total)
             for space in map(client.space, names)]
    # Without a total, its pools are not running.
    return max((f for f in found if f.total), key=lambda f: f.available, default=None)
