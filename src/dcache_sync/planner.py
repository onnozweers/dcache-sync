"""The three-way comparison: what should happen to each path.

For every path we look at three versions: local now (L), remote now (R)
and the base (B), what both sides were after the last successful sync.
Comparing each side with the base tells us *which side changed*, which
two-way tools can't know (is a file missing locally because it was
deleted here, or because it was created on the other side?).

==========  ===========  ================================================
local       remote       result
==========  ===========  ================================================
changed     unchanged    copy local to remote (upload, or delete remote)
unchanged   changed      copy remote to local (download, or delete local)
changed     changed      same content: just record it; otherwise conflict
==========  ===========  ================================================

Deletion never wins over a modification: a file deleted on one side but
changed on the other is restored. A conflict never overwrites anything:
the local version is renamed to a conflict copy and both are kept.

Planning is a pure function of the three inputs, so it can be tested
without any I/O and shown as a dry run.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable, Optional

from dcache_sync import checksum as cks
from dcache_sync.models import BaseRecord, Entry, Snapshot, parent_of

#: Kinds of action, in the order they are executed.
ORDER = [
    "mkdir_remote", "mkdir_local",
    "move_remote", "move_local",
    "upload", "download", "conflict", "record",
    "delete_remote", "delete_local",
    "rmdir_remote", "rmdir_local",
    "drop",
]
DELETES = ("delete_remote", "delete_local")


@dataclass
class Action:
    kind: str
    path: str
    local: Optional[Entry] = None
    remote: Optional[Entry] = None
    base: Optional[BaseRecord] = None
    #: For moves: the old path.
    source: Optional[str] = None
    reason: str = ""

    def describe(self) -> str:
        arrow = {
            "upload": "local -> dCache", "download": "dCache -> local",
            "delete_remote": "delete in dCache", "delete_local": "delete locally",
            "move_remote": "rename in dCache", "move_local": "rename locally",
            "mkdir_remote": "new folder in dCache", "mkdir_local": "new local folder",
            "rmdir_remote": "remove folder in dCache", "rmdir_local": "remove local folder",
            "conflict": "CONFLICT, keeping both", "record": "already in sync",
            "drop": "forget",
        }.get(self.kind, self.kind)
        what = f"{self.source} -> {self.path}" if self.source else self.path
        return f"{arrow:24} {what}" + (f"  ({self.reason})" if self.reason else "")


@dataclass
class Skip:
    path: str
    reason: str


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)
    skipped: list[Skip] = field(default_factory=list)
    #: Local files that changed too recently to sync them now.
    recent: list[str] = field(default_factory=list)

    def of(self, *kinds: str) -> list[Action]:
        return [a for a in self.actions if a.kind in kinds]

    @property
    def deletes(self) -> int:
        return len(self.of(*DELETES))

    @property
    def work(self) -> list[Action]:
        """Actions that change something on disk or in dCache."""
        return [a for a in self.actions if a.kind not in ("record", "drop")]


ON_TAPE = "only on tape in dCache; stage it to sync it"
UNAVAILABLE = "temporarily not available in dCache"

LocalDigest = Callable[[str, tuple], dict]


def plan(
    local: Snapshot,
    remote: Snapshot,
    base: dict[str, BaseRecord],
    local_digest: Optional[LocalDigest] = None,
    case_insensitive: bool = False,
    name_problem: Callable[[str], Optional[str]] = lambda rel: None,
) -> Plan:
    result = Plan()
    blocked = _case_collisions(remote, case_insensitive, result)

    paths = set(local.entries) | set(remote.entries) | set(base)
    for path in sorted(paths):
        if local.is_uncertain(path) or remote.is_uncertain(path):
            continue  # can't tell what happened: leave it alone this round
        if path in blocked:
            continue
        L = local.entries.get(path)
        R = remote.entries.get(path)
        B = base.get(path)

        if R is not None and L is None:
            problem = name_problem(path)
            if problem:
                result.skipped.append(Skip(path, f"name {problem}"))
                continue

        if (L and L.is_dir) or (R and R.is_dir) or (B and B.is_dir and not L and not R):
            _plan_dir(path, L, R, B, result)
        else:
            _plan_file(path, L, R, B, result, local_digest)

    _detect_renames(result, base)
    result.actions.sort(key=_sort_key)
    return result


# ---- files ----

def _plan_file(path, L, R, B, result: Plan, local_digest) -> None:
    add = result.actions.append

    if B is not None and B.is_dir:
        B = None  # was a directory, is a file now: treat as new
    l_changed = _local_changed(L, B)
    r_changed = _remote_changed(R, B)

    if L and R:
        if B is not None and not l_changed and not r_changed:
            return
        if B is not None and l_changed and not r_changed:
            add(Action("upload", path, L, R, B, reason="changed locally"))
        elif B is not None and r_changed and not l_changed:
            _download(path, L, R, B, result, "changed in dCache")
        elif _same_content(L, R, local_digest):
            add(Action("record", path, L, R, B))
        elif not R.online:
            add(Action("conflict", path, L, R, B, reason="dCache copy is " +
                       ("temporarily not available" if R.unavailable else "on tape")))
        else:
            add(Action("conflict", path, L, R, B,
                       reason="changed on both sides" if B else "different file on each side"))
    elif L and not R:
        if B is None or l_changed:
            add(Action("upload", path, L, None, B,
                       reason="new" if B is None else "changed locally, deleted in dCache"))
        else:
            add(Action("delete_local", path, L, None, B, reason="deleted in dCache"))
    elif R and not L:
        if B is None or r_changed:
            _download(path, None, R, B, result,
                      "new" if B is None else "changed in dCache, deleted locally")
        else:
            add(Action("delete_remote", path, None, R, B, reason="deleted locally"))
    elif B is not None:
        add(Action("drop", path, base=B))


def _download(path, L, R, B, result: Plan, reason: str) -> None:
    if not R.online:
        result.skipped.append(Skip(path, UNAVAILABLE if R.unavailable else ON_TAPE))
        return
    result.actions.append(Action("download", path, L, R, B, reason=reason))


def _local_changed(L: Optional[Entry], B: Optional[BaseRecord]) -> bool:
    if B is None or L is None:
        return (L is None) != (B is None)
    same = cks.matches(B.checksum, L.checksums)
    if same is None:
        return L.size != B.size or L.mtime_ns != B.local_mtime_ns
    return not same


def _remote_changed(R: Optional[Entry], B: Optional[BaseRecord]) -> bool:
    if B is None or R is None:
        return (R is None) != (B is None)
    # dCache files are write-once: same PNFS ID means same content.
    if R.fileid and B.remote_fileid:
        return R.fileid != B.remote_fileid
    same = cks.matches(B.checksum, R.checksums)
    return True if same is None else not same


def _same_content(L: Entry, R: Entry, local_digest) -> bool:
    if L.size != R.size:
        return False
    same = cks.same(L.checksums, R.checksums)
    if same is None and local_digest is not None:
        needed = tuple(a for a in cks.PREFERRED if a in R.checksums)
        if needed:
            same = cks.same(local_digest(L.path, needed), R.checksums)
    return bool(same)


# ---- directories ----

def _plan_dir(path, L, R, B, result: Plan) -> None:
    add = result.actions.append
    if (L and not L.is_dir) or (R and not R.is_dir):
        result.skipped.append(Skip(path, "is a file on one side and a folder on the other"))
        return
    if L and R:
        if B is None:
            add(Action("record", path, L, R))
    elif L:
        if B is None:
            add(Action("mkdir_remote", path, L, reason="new"))
        else:
            add(Action("rmdir_local", path, L, base=B, reason="deleted in dCache"))
    elif R:
        if B is None:
            add(Action("mkdir_local", path, None, R, reason="new"))
        else:
            add(Action("rmdir_remote", path, None, R, B, reason="deleted locally"))
    elif B is not None:
        add(Action("drop", path, base=B))


# ---- renames ----

def _detect_renames(result: Plan, base: dict[str, BaseRecord]) -> None:
    """Turn "delete old + transfer new" pairs into a cheap rename.

    Locally we recognise a moved file by its checksum; in dCache by its
    PNFS ID, which a move keeps.
    """
    actions = result.actions

    gone_remote = defaultdict(list)   # local deletes we'd propagate to dCache
    for a in actions:
        if a.kind == "delete_remote" and a.base and a.base.checksum:
            gone_remote[(a.base.checksum, a.base.size)].append(a)
    for up in [a for a in actions if a.kind == "upload" and a.base is None and a.remote is None]:
        key = (cks.best(up.local.checksums), up.local.size)
        if gone_remote.get(key):
            old = gone_remote[key].pop(0)
            _replace(actions, old, up, Action(
                "move_remote", up.path, up.local, old.remote, old.base,
                source=old.path, reason="renamed locally"))

    gone_local = {}
    for a in actions:
        if a.kind == "delete_local" and a.base and a.base.remote_fileid:
            gone_local[a.base.remote_fileid] = a
    for down in [a for a in actions if a.kind == "download" and a.base is None and a.local is None]:
        old = gone_local.pop(down.remote.fileid, None) if down.remote.fileid else None
        if old is not None:
            _replace(actions, old, down, Action(
                "move_local", down.path, old.local, down.remote, old.base,
                source=old.path, reason="renamed in dCache"))


def _replace(actions: list, old: Action, new: Action, move: Action) -> None:
    actions.remove(old)
    actions[actions.index(new)] = move


def _sort_key(a: Action):
    depth = a.path.count("/")
    # Create parents first; remove children first.
    if a.kind.startswith("rmdir"):
        depth = -depth
    return (ORDER.index(a.kind), depth, a.path)


def _case_collisions(remote: Snapshot, case_insensitive: bool, result: Plan) -> set[str]:
    if not case_insensitive:
        return set()
    groups = defaultdict(list)
    for p in remote.entries:
        groups[p.lower()].append(p)
    blocked = set()
    for same in groups.values():
        if len(same) > 1:
            for p in same:
                blocked.add(p)
                result.skipped.append(
                    Skip(p, "differs only in upper/lower case from " +
                         ", ".join(x for x in same if x != p) +
                         "; this computer can't keep both"))
    return blocked


def parents(path: str) -> list[str]:
    out = []
    while True:
        path = parent_of(path)
        if not path:
            return out
        out.append(path)
