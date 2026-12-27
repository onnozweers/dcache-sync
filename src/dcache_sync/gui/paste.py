"""Pasting a macaroon that someone sent."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QLabel, QPlainTextEdit, QVBoxLayout, QWidget,
)

from dcache_sync.gui.texts import tr


def new_file() -> Path:
    """Where to keep a pasted macaroon. Not in the synced folder, and not in
    ~/.local/share/dcache-sync: that may be where the program is installed."""
    value = os.environ.get("XDG_CONFIG_HOME", "")
    base = Path(value) if os.path.isabs(value) else Path.home() / ".config"
    return base / "dcache-sync/macaroons" / f"{uuid.uuid4().hex[:8]}.conf"


class PasteDialog(QDialog):
    """Calls ``use`` with the macaroon. If that raises an error, it's shown and
    the dialog stays open."""

    def __init__(self, parent: Optional[QWidget], use: Callable[[str], None],
                 folders: tuple[str, ...] = ()) -> None:
        """The macaroon must be good for these dCache folders."""
        super().__init__(parent)
        self._use, self._folders = use, folders
        self.setWindowTitle(tr("Paste a macaroon"))
        self.resize(520, 260)
        label = QLabel(tr("Paste the macaroon here, or the whole text of the file it is in. "
                          "It is saved in a file that only you can read."))
        label.setWordWrap(True)
        self.text = QPlainTextEdit()
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        self.ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText(tr("Use this macaroon"))
        self.ok_button.setEnabled(False)
        buttons.accepted.connect(self._ok)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        for widget in (label, self.text, self.message, buttons):
            layout.addWidget(widget)
        self.text.textChanged.connect(self._on_changed)

    def _on_changed(self) -> None:
        self.message.clear()
        self.ok_button.setEnabled(bool(self.text.toPlainText().strip()))

    def _ok(self) -> None:
        from dcache_sync import macaroon

        try:
            token = macaroon.find(self.text.toPlainText())
            macaroon.check(token, *self._folders)
            macaroon.check_expiry(token)
            self._use(token)
        except (macaroon.LoginProblem, OSError) as exc:
            self.message.setText(str(exc))
            return
        self.accept()
