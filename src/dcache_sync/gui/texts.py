"""All texts about the status of a folder."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Optional

from PySide6.QtCore import QCoreApplication

from dcache_sync.progress import format_size
from dcache_sync.status import MassDelete, Phase, ProgressInfo, Space, Status, Trash

if TYPE_CHECKING:
    from dcache_sync.macaroon import Macaroon


def tr(text: str, n: int = -1, **values: object) -> str:
    """Translate a text. With ``n``, ``%n`` is replaced by it, and a
    translation can have different forms for different numbers. In English,
    "(s)" becomes "" or "s"."""
    result = QCoreApplication.translate("dcache-sync", text, None, n)
    if n >= 0:
        result = re.sub(r"\(s\)", "" if n == 1 else "s", result)
    return result.format(**values) if values else result


def duration(seconds: float) -> str:
    if seconds < 60:
        # Not every second another number.
        return tr("%n second(s)", max(5, 5 * round(seconds / 5)))
    minutes = round(seconds / 60)
    if minutes < 60:
        return tr("%n minute(s)", minutes)
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return tr("{h} h {m} min", h=hours, m=minutes)
    return tr("%n day(s)", round(hours / 24))


def title(status: Status, finishing: bool = False) -> str:
    """What is going on, in a few words."""
    if finishing:
        return tr("Finishing the current files")
    if status.phase is Phase.IDLE and status.pending:
        return tr("Looking for changes")
    if status.phase is Phase.IDLE and status.errors:
        return tr("%n file(s) could not be synced", status.errors)
    return {
        Phase.STARTING: tr("Starting"),
        Phase.SCANNING: tr("Looking for changes"),
        Phase.SYNCING: tr("Syncing"),
        Phase.IDLE: tr("Up to date"),
        Phase.PAUSED: tr("Paused"),
        Phase.OFFLINE: tr("dCache can't be reached"),
        Phase.AUTH: tr("Can't log in to dCache"),
        Phase.FULL: tr("No space left"),
        Phase.CONFIRM: tr("Many files would be deleted"),
        Phase.ERROR: tr("Something is wrong"),
        Phase.STOPPED: tr("Stopped"),
    }[status.phase]


def details(status: Status, progress: Optional[ProgressInfo], finishing: bool = False) -> str:
    """More about it; may be empty."""
    if finishing and progress is not None:
        return finish_time(progress)
    phase = status.phase
    if phase in (Phase.SCANNING, Phase.SYNCING):
        if progress is None:
            return ""
        return "\n".join(filter(None, (progress_text(progress), busy(progress))))
    if phase is Phase.IDLE:
        parts = []
        if status.pending:
            parts.append(tr("Something has changed; it will be synced now."))
        if status.errors:
            parts.append(tr("Trying again later. The reason is in the Activity tab."))
        if status.skipped:
            parts.append(tr("%n file(s) skipped; see the Activity tab.",
                            status.skipped))
        return " ".join(parts)
    if phase is Phase.CONFIRM and status.question is not None:
        return many_deletes(status.question)
    if phase is Phase.OFFLINE:
        return tr("Syncing goes on by itself when dCache is back.")
    return status.message


def waiting_for_agent() -> str:
    return tr("Waiting for oidc-agent. Maybe it is asking for your password in another window.")


def contents(status: Status) -> str:
    """How much is in the folder; only if it is up to date."""
    found = status.contents
    if found is None or status.phase is not Phase.IDLE or status.pending or status.errors:
        return ""
    return tr("Locally: {what}", what=", ".join([
        tr("{number} file(s)", found.files, number=f"{found.files:,}"),
        tr("{number} folder(s)", found.folders, number=f"{found.folders:,}"),
        format_size(found.size)]))


def space(status: Status, found: Optional[Space]) -> str:
    """How much more fits in dCache; only if it is up to date, or full. The
    window puts "In dCache:" before it."""
    if found is None or not (contents(status) or status.phase is Phase.FULL):
        return ""
    limit = found.tightest
    what = {"user": tr("your quota"), "group": tr("group quota"),
            "poolgroup": tr("poolgroup"), "poolgroups": tr("poolgroups")}[limit.kind]
    if not limit.available:
        return tr("no space available ({what})", what=what)
    return tr("about {size} available ({what})",
              size=format_size(limit.available), what=what)


def space_details(found: Optional[Space]) -> str:
    """All limits that we know."""
    if found is None:
        return ""
    names = {"user": tr("Your quota"), "group": tr("Group quota"),
             "poolgroup": tr("Poolgroup"), "poolgroups": tr("Poolgroups")}
    lines = [tr("{what}: {size} of {total} available", what=names[limit.kind],
                size=format_size(limit.available), total=format_size(limit.total))
             for limit in found.limits]
    kinds = {limit.kind for limit in found.limits}
    if kinds & {"user", "group"}:
        lines.append(tr("It can take many hours before dCache counts new or deleted "
                        "files for a quota."))
    if found.tape and kinds - {"user", "group"}:
        lines.append(tr("The poolgroup gets space again when files have been written to tape."))
    return "\n".join(lines)


def trash(status: Status, found: Optional[Trash]) -> str:
    """What could make space, or be restored; shown together with the space."""
    if found is None or not found.files or not (
            contents(status) or status.phase is Phase.FULL):
        return ""
    return tr("{size} in the trash", size=format_size(found.size))


def trash_details(found: Optional[Trash]) -> str:
    if found is None or not found.files:
        return ""
    return tr("In the trash: %n file(s), deleted ones and old versions.\n"
              "Click to restore files, or to empty the trash, which makes space.",
              found.files)


def macaroon(found: Macaroon, urgent: bool, now: float) -> str:
    """Until when we can log in."""
    if found.expires is None:
        return tr("Logged in with a macaroon.")
    if found.expires <= now:
        return tr("The macaroon expired on {date}. Ask for a new one.", date=found.expiry_text)
    if urgent:
        return tr("The macaroon is valid until {date}: {time} left. Ask for a new one.",
                  date=found.expiry_text, time=duration(found.expires - now))
    return tr("The macaroon is valid until {date}.", date=found.expiry_text)


def many_deletes(q: MassDelete) -> str:
    parts = [tr("Nothing was deleted yet.")]
    if q.in_dcache:
        parts.append(tr("%n file(s) disappeared from this computer.", len(q.in_dcache)))
    if q.locally:
        parts.append(tr("%n file(s) disappeared from dCache.", len(q.locally)))
    parts.append(tr("Should they be deleted on the other side too, or restored?"))
    return " ".join(parts)


def change(kind: str) -> str:
    """What was done, for the Activity tab."""
    return {
        "upload": tr("Uploaded"),
        "download": tr("Downloaded"),
        "mkdir_remote": tr("New folder in dCache"),
        "mkdir_local": tr("New folder"),
        "move_remote": tr("Renamed in dCache"),
        "move_local": tr("Renamed"),
        "conflict": tr("Conflict"),
        "delete_remote": tr("Deleted in dCache"),
        "delete_local": tr("Moved to the trash"),
        "rmdir_remote": tr("Folder removed in dCache"),
        "rmdir_local": tr("Folder removed"),
    }.get(kind, kind)


def plan(kind: str) -> str:
    """What will be done, for the first sync of a folder."""
    return {
        "upload": tr("Upload"),
        "download": tr("Download"),
        "mkdir_remote": tr("Create folder in dCache"),
        "mkdir_local": tr("Create folder"),
        "move_remote": tr("Rename in dCache"),
        "move_local": tr("Rename"),
        "conflict": tr("Conflict, keep both"),
        "delete_remote": tr("Delete in dCache"),
        "delete_local": tr("Move to the trash"),
        "rmdir_remote": tr("Remove folder in dCache"),
        "rmdir_local": tr("Remove folder"),
    }.get(kind, kind)


def progress_text(p: ProgressInfo) -> str:
    speed = tr("{speed}/s", speed=format_size(p.speed))
    if p.total_files is None or p.total_size is None:
        # Reading local files: how many there are is not known beforehand.
        if not (p.files or p.size):
            return ""
        return tr("Reading: {files}, {size}, {speed}", speed=speed,
                  files=tr("%n file(s)", p.files), size=format_size(p.size))
    if not p.transferring:
        what = {
            "mkdir_remote": tr("Creating folders in dCache"),
            "mkdir_local": tr("Creating folders"),
            "move_remote": tr("Renaming in dCache"),
            "move_local": tr("Renaming"),
            "conflict": tr("Keeping both versions of files"),
            "delete_remote": tr("Deleting in dCache"),
            "delete_local": tr("Moving deleted files to the trash"),
            "rmdir_remote": tr("Removing folders in dCache"),
            "rmdir_local": tr("Removing folders"),
        }.get(p.kind, tr("Comparing"))
        parts = [tr("{what}: {number} of {total}", what=what,
                    number=f"{p.files:,}", total=f"{p.total_files:,}")]
        if p.seconds_left is not None:
            parts.append(tr("about {time} left", time=duration(p.seconds_left)))
        return ", ".join(parts)
    verb = tr("Uploading") if p.kind == "upload" else tr("Downloading")
    parts = [tr("{verb} {number} of {files}", verb=verb,
                number=min(p.files + 1, p.total_files), files=tr("%n file(s)", p.total_files)),
             tr("{done} of {total}", done=format_size(p.size, p.total_size),
                total=format_size(p.total_size)), speed]
    if all_waiting(p):
        return ", ".join(parts[:-1]) + "\n" + waiting(p)
    if p.seconds_left is not None:
        parts.append(tr("about {time} left", time=duration(p.seconds_left)))
    return ", ".join(parts)


def all_waiting(p: ProgressInfo) -> bool:
    """Nothing is being sent any more."""
    return 0 < p.waiting_files == p.busy_files


def waiting(p: ProgressInfo) -> str:
    return tr("Waiting for dCache to confirm %n file(s) ({time} so far)", p.waiting_files,
              time=duration(p.waiting_seconds))


def busy(p: ProgressInfo) -> str:
    """That dCache has a queue, if so."""
    if p.at_a_time is None:
        return ""
    speed = (tr("transferring one file at a time") if p.at_a_time == 1 else
             tr("transferring at most %n file(s) at a time", p.at_a_time))
    if p.queued:
        return tr("dCache is busy, with %n transfer(s) waiting; {speed}.", p.queued, speed=speed)
    return tr("dCache is busy; {speed}.", speed=speed)


def finish_time(p: ProgressInfo) -> str:
    if not p.busy_files:
        return ""
    if all_waiting(p):
        return waiting(p)
    files = tr("%n file(s)", p.busy_files)
    if p.busy_seconds_left is None:
        return files
    return tr("{files}, about {time}", files=files, time=duration(p.busy_seconds_left))
