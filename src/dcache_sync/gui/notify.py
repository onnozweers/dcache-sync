"""Notifications: only for what you must do or know, and once per problem."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QObject

from dcache_sync.gui import texts
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.texts import tr
from dcache_sync.status import Activity, Phase

TELL = (Phase.CONFIRM, Phase.AUTH, Phase.FULL)
#: In these, the problem is over.
FINE = (Phase.SYNCING, Phase.IDLE)


class Notifier(QObject):
    """``show`` is called with a title, a text and whether it's about something
    in the Activity tab."""

    def __init__(self, show: Callable[[str, str, bool], None]) -> None:
        super().__init__()
        self._show = show
        self._told: dict[Folder, Phase] = {}
        self._conflicts: dict[Folder, list[Activity]] = {}

    def add(self, folder: Folder) -> None:
        self._conflicts[folder] = []
        folder.activity.connect(lambda new: self._on_activity(folder, new))
        folder.changed.connect(lambda: self._on_changed(folder))

    def remove(self, folder: Folder) -> None:
        self._conflicts.pop(folder, None)
        self._told.pop(folder, None)

    def _tell(self, folder: Folder, title: str, text: str, about_activity: bool) -> None:
        if len(self._conflicts) > 1:
            title = f"{title} ({folder.name})"
        self._show(title, text, about_activity)

    def _on_activity(self, folder: Folder, new: list[Activity]) -> None:
        if folder in self._conflicts:
            self._conflicts[folder] += [a for a in new if a.kind == "conflict"]

    def _on_changed(self, folder: Folder) -> None:
        phase = folder.status.phase
        if phase in FINE:
            self._told.pop(folder, None)
        elif phase in TELL and self._told.get(folder) is not phase:
            self._told[folder] = phase
            self._tell(folder, texts.title(folder.status),
                       texts.details(folder.status, None), False)
        conflicts = self._conflicts.get(folder)
        if conflicts and phase is not Phase.SYNCING:      # all of this round together
            if len(conflicts) == 1:
                text = tr("{path} was changed on both sides. Your version is now {other}.",
                          path=conflicts[0].path, other=conflicts[0].other)
            else:
                text = tr("%n file(s) were changed on both sides. Both versions were kept.",
                          len(conflicts))
            conflicts.clear()
            self._tell(folder, tr("Conflict"), text, True)
