"""The fields for the address of dCache and how to log in; used when adding a
folder and in the settings."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QWidget,
)

from dcache_sync import setup
from dcache_sync.config import Config
from dcache_sync.gui.jobs import Job
from dcache_sync.gui.texts import tr

#: Fields of Config; at most one is set.
METHODS = ("netrc", "tokenfile", "tokenclient", "proxy")
#: For these, empty means the usual place.
HAS_DEFAULT = ("netrc", "proxy")


def error_text(exc: Exception) -> str:
    return str(exc) or type(exc).__name__


class LoginFields(QWidget):
    changed = Signal()

    def __init__(self, connect: Callable[[Config], object]) -> None:
        super().__init__()
        self._connect = connect
        self._job: Optional[Job] = None
        #: Gives the settings to test, or raises SetupError.
        self.config: Callable[[], Config] = lambda: Config(remote_root="/")
        self.api = QLineEdit()
        self.api.setPlaceholderText("https://dcache.example.org:3880/api/v1")
        self.method = QComboBox()
        for key, text in (("netrc", tr("User name and password in a netrc file")),
                          ("tokenfile", tr("Token in a file")),
                          ("tokenclient", tr("oidc-agent account")),
                          ("proxy", tr("X.509 proxy certificate")),
                          ("", tr("As configured for ADA"))):
            self.method.addItem(text, key)
        self.value = QLineEdit()
        self.value_label = QLabel()
        self.browse = QPushButton(tr("Browse…"))
        self.browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.value)
        row.addWidget(self.browse)
        self.test_button = QPushButton(tr("Test connection"))
        self.test_button.clicked.connect(self.test)
        self.result = QLabel()
        self.result.setTextFormat(Qt.TextFormat.PlainText)
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        test = QHBoxLayout()
        test.addWidget(self.test_button)
        test.addWidget(self.result, stretch=1)
        form = QFormLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.addRow(tr("Address of the dCache API"), self.api)
        form.addRow(tr("Log in with"), self.method)
        form.addRow(self.value_label, row)
        form.addRow("", test)
        self.method.currentIndexChanged.connect(self._on_method)
        for signal in (self.api.textChanged, self.value.textChanged,
                       self.method.currentIndexChanged):
            signal.connect(self._on_changed)
        self._on_method()

    @property
    def key(self) -> str:
        return self.method.currentData()

    def _on_method(self) -> None:
        key = self.key
        self.value_label.setText({"tokenclient": tr("Account"), "": ""}.get(key, tr("File")))
        self.value.setPlaceholderText({"netrc": "~/.netrc", "proxy": tr("the usual place"),
                                       "tokenfile": tr("required"),
                                       "tokenclient": tr("required")}.get(key, ""))
        self.value.setEnabled(bool(key))
        self.browse.setEnabled(key not in ("", "tokenclient"))

    def _on_changed(self) -> None:
        self.result.clear()
        self.changed.emit()

    def _browse(self) -> None:
        name, _ = QFileDialog.getOpenFileName(self, self.method.currentText(), str(Path.home()))
        if name:
            self.value.setText(name)

    # ---- from and to a Config ----

    def show_config(self, config: Config) -> None:
        self.api.setText(config.api or "")
        key = next((m for m in METHODS if getattr(config, m) is not None), "")
        self.method.setCurrentIndex(self.method.findData(key))
        self.value.setText(getattr(config, key) if key else "")

    def fill(self, config: Config) -> None:
        """Put the fields in ``config``. Raises SetupError if something is missing."""
        value = self.value.text().strip()
        if self.key and not value and self.key not in HAS_DEFAULT:
            raise setup.SetupError(tr("Fill in the token file.") if self.key == "tokenfile"
                                   else tr("Fill in the oidc-agent account."))
        if value and self.key != "tokenclient":
            value = str(Path(value).expanduser())
        api = self.api.text().strip()
        if api and not api.startswith("https://"):
            raise setup.SetupError(tr("The address must start with https://"))
        config.api = api or None
        for method in METHODS:
            setattr(config, method, value if method == self.key else None)

    # ---- testing ----

    def test(self) -> None:
        try:
            config = self.config()
        except setup.SetupError as exc:
            self.result.setText(str(exc))
            return
        self.test_button.setEnabled(False)
        self.result.setText(tr("Connecting…"))
        self._job = Job(lambda: setup.check_connection(config, self._connect),
                        lambda found: self._tested(config, *found), self._failed)

    def _tested(self, config: Config, username: str, exists: bool) -> None:
        self.test_button.setEnabled(True)
        text = (tr("Logged in as {name}.", name=username) if username
                else tr("The connection works."))
        if not exists:
            text += " " + tr("The folder {path} doesn't exist in dCache.",
                             path=config.remote_root)
        self.result.setText(text)

    def _failed(self, exc: Exception) -> None:
        self.test_button.setEnabled(True)
        self.result.setText(error_text(exc))

    def forget(self) -> None:
        if self._job is not None:
            self._job.forget()
