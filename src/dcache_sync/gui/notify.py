"""Notifications: only for what you must do or know, and once per problem. They
are withdrawn when the problem is over."""

from __future__ import annotations

import json
import time
from typing import Callable, Optional

from PySide6.QtCore import QObject, QSettings

from dcache_sync.gui import texts
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.texts import tr
from dcache_sync.status import Activity, Phase

#: Withdraws a notification. None if there is none, or if that isn't possible.
Withdraw = Optional[Callable[[], None]]

TELL = (Phase.CONFIRM, Phase.AUTH, Phase.FULL)
#: In these, the problem is over.
FINE = (Phase.SYNCING, Phase.IDLE)


class Notifier(QObject):
    """``show`` is called with a title, a text and whether it's about something
    in the Activity tab. It may return a function that withdraws it."""

    def __init__(self, show: Callable[[str, str, bool], Withdraw],
                 settings: QSettings) -> None:
        super().__init__()
        self._show, self._settings = show, settings
        self._told: dict[Folder, Phase] = {}
        self._conflicts: dict[Folder, list[Activity]] = {}
        #: The problem and the warning about a macaroon that are shown now.
        self._problems: dict[Folder, Withdraw] = {}
        self._warnings: dict[Folder, Withdraw] = {}

    def add(self, folder: Folder) -> None:
        self._conflicts[folder] = []
        folder.activity.connect(lambda new: self._on_activity(folder, new))
        folder.changed.connect(lambda: self._on_changed(folder))

    def remove(self, folder: Folder) -> None:
        self._conflicts.pop(folder, None)
        self._told.pop(folder, None)
        self._withdraw(self._problems, folder)
        self._withdraw(self._warnings, folder)

    @staticmethod
    def _withdraw(shown: dict[Folder, Withdraw], folder: Folder) -> None:
        withdraw = shown.pop(folder, None)
        if withdraw is not None:
            withdraw()

    def _tell(self, folder: Folder, title: str, text: str, about_activity: bool,
              ) -> Withdraw:
        if len(self._conflicts) > 1:
            title = f"{title} ({folder.name})"
        return self._show(title, text, about_activity)

    def _on_activity(self, folder: Folder, new: list[Activity]) -> None:
        if folder in self._conflicts:
            self._conflicts[folder] += [a for a in new if a.kind == "conflict"]

    def _warn_about_macaroon(self, folder: Folder) -> None:
        """Twice at most for each macaroon, also if the program restarts."""
        found, urgent = folder.macaroon, folder.macaroon_warning
        if not urgent or found.expires <= time.time():
            self._withdraw(self._warnings, folder)
            return
        try:
            told = json.loads(self._settings.value("macaroon_told") or "{}")
            expires, level = told.get(str(folder.root), (0, 0))
        except (TypeError, ValueError, AttributeError):
            told, expires, level = {}, 0, 0
        if expires == found.expires and level >= urgent:
            return
        told[str(folder.root)] = found.expires, urgent
        self._settings.setValue("macaroon_told", json.dumps(told))
        self._withdraw(self._warnings, folder)
        self._warnings[folder] = self._tell(
            folder, tr("You need a new macaroon soon"),
            texts.macaroon(found, True, time.time()), False)

    def _on_changed(self, folder: Folder) -> None:
        self._warn_about_macaroon(folder)
        phase = folder.status.phase
        if phase in FINE:
            self._told.pop(folder, None)
            self._withdraw(self._problems, folder)
        elif phase in TELL and self._told.get(folder) is not phase:
            self._told[folder] = phase
            text = (texts.macaroon(folder.macaroon, True, time.time())
                    if folder.macaroon_expired else texts.details(folder.status, None))
            self._withdraw(self._problems, folder)
            self._problems[folder] = self._tell(folder, texts.title(folder.status), text, False)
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
