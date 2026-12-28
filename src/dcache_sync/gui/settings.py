"""The Settings tab: a few for the program, and a page for each folder."""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
    QPushButton, QScrollArea, QSpinBox, QStackedWidget, QVBoxLayout, QWidget,
)

from dcache_sync import setup
from dcache_sync.config import DEFAULT_IGNORE, TRASH, Config
from dcache_sync.gui import desktop
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.login import LoginFields, error_text
from dcache_sync.gui.texts import tr
from dcache_sync.limiter import SLOWEST
from dcache_sync.version import version

#: Our own files; syncing those would go wrong.
ALWAYS_IGNORED = [p for p in DEFAULT_IGNORE if "dcache-sync" in p]


def number(low: int, high: int, suffix: str = "") -> QSpinBox:
    box = QSpinBox()
    box.setRange(low, high)
    box.setSuffix(suffix)
    box.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    box.wheelEvent = lambda event: event.ignore()      # scrolling must not change it
    return box


class SettingsPage(QWidget):
    #: The new settings, which have been checked.
    save_wanted = Signal(object)

    def __init__(self, folder: Folder, connect: Callable) -> None:
        super().__init__()
        self.folder = folder
        self.changed = False
        self._loading = False
        self.login = LoginFields(connect)
        self.login.config = self._config
        self.transfers = number(1, 64)
        self.small_transfers = number(1, 64)
        self.ignore = QPlainTextEdit()
        self.ignore.setMinimumHeight(90)
        self.events = QCheckBox(tr("Notice changes in dCache right away (events)"))
        self.poll = number(1, 24 * 60, tr(" min"))
        self.api_concurrency = number(1, 64)
        self.max_deletes = number(1, 1_000_000)
        self.use_trash = QCheckBox(tr("Move deleted files to a trash folder in dCache"))
        self.trash = QLineEdit()
        self.trash.setPlaceholderText(tr("{name} in the synced folder", name=TRASH))
        self.use_trash.toggled.connect(self.trash.setEnabled)
        self.door = QLineEdit()
        self.door.setPlaceholderText(tr("found automatically"))
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.save_button = QPushButton(tr("Save"))
        self.save_button.clicked.connect(self.save)
        self.undo_button = QPushButton(tr("Undo changes"))
        self.undo_button.clicked.connect(self.load)

        def group(title: str, *rows) -> QGroupBox:
            box = QGroupBox(title)
            form = QFormLayout(box)
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
            for row in rows:
                form.addRow(*row)
            return box
        page = QWidget()
        column = QVBoxLayout(page)
        name = QLabel(str(folder.root))
        name.setTextFormat(Qt.TextFormat.PlainText)
        column.addWidget(name)
        column.addWidget(group(tr("Connection"), (self.login,)))
        column.addWidget(group(
            tr("Transfers at the same time"),
            (tr("Large files"), self.transfers),
            (tr("Small files (up to 1 MB)"), self.small_transfers)))
        column.addWidget(group(tr("Don't sync files like these (one per line)"), (self.ignore,)))
        column.addWidget(group(
            tr("Advanced"),
            (self.events,),
            (tr("Without events, look every"), self.poll),
            (tr("Requests to dCache at the same time"), self.api_concurrency),
            (tr("Ask before deleting more files than"), self.max_deletes),
            (self.use_trash,),
            (tr("Another trash folder in dCache"), self.trash),
            (tr("Address of the WebDAV door"), self.door)))
        column.addStretch()
        inner = QScrollArea()
        inner.setWidget(page)
        inner.setWidgetResizable(True)
        inner.setFrameShape(QScrollArea.Shape.NoFrame)
        # The buttons stay visible below what scrolls.
        layout = QVBoxLayout(self)
        layout.addWidget(inner)
        buttons = QHBoxLayout()
        buttons.addWidget(self.message, stretch=1)
        buttons.addWidget(self.undo_button)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)
        self.fields = inner

        for signal in (self.login.changed, self.transfers.valueChanged,
                       self.small_transfers.valueChanged, self.ignore.textChanged,
                       self.events.toggled, self.poll.valueChanged,
                       self.api_concurrency.valueChanged, self.max_deletes.valueChanged,
                       self.use_trash.toggled, self.trash.textChanged, self.door.textChanged):
            signal.connect(self._on_changed)
        self.load()

    def _on_changed(self, *_args) -> None:
        if not self._loading:
            self._set_changed(True)

    def _set_changed(self, changed: bool) -> None:
        self.changed = changed
        self.save_button.setEnabled(changed)
        self.undo_button.setEnabled(changed)
        self.message.clear()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self.changed:                 # the file may have been edited
            message = self.message.text()
            self.load()
            self.message.setText(self.message.text() or message)

    def load(self) -> None:
        """Show the settings as they are saved."""
        try:
            c = Config.load(self.folder.root)
        except Exception as exc:
            self._set_changed(False)
            self.fields.setEnabled(False)
            self.message.setText(error_text(exc))
            return
        self.fields.setEnabled(True)
        self._loading = True
        try:
            self.login.show_config(c)
            self.login.drop_pasted(c.tokenfile)
            self.transfers.setValue(c.transfers)
            self.small_transfers.setValue(c.small_transfers)
            self.ignore.setPlainText("\n".join(p for p in c.ignore if p not in ALWAYS_IGNORED))
            self.events.setChecked(c.use_events)
            self.poll.setValue(max(1, round(c.poll_interval / 60)))
            self.api_concurrency.setValue(c.api_concurrency)
            self.max_deletes.setValue(c.max_deletes)
            self.use_trash.setChecked(c.use_remote_trash)
            self.trash.setEnabled(c.use_remote_trash)
            self.trash.setText(c.remote_trash or "")
            self.door.setText(c.webdav_door or "")
        finally:
            self._loading = False
        self._set_changed(False)

    def _config(self) -> Config:
        """The settings as they are in the fields. Raises SetupError."""
        try:
            c = Config.load(self.folder.root)     # also has settings that aren't shown
        except Exception as exc:
            raise setup.SetupError(error_text(exc)) from exc
        self.login.fill(c)
        c.transfers = self.transfers.value()
        c.small_transfers = self.small_transfers.value()
        lines = [line.strip() for line in self.ignore.toPlainText().splitlines()]
        c.ignore = ALWAYS_IGNORED + [x for x in lines if x and x not in ALWAYS_IGNORED]
        c.use_events = self.events.isChecked()
        if round(c.poll_interval / 60) != self.poll.value():     # keep e.g. 90 s otherwise
            c.poll_interval = 60 * self.poll.value()
        c.api_concurrency = self.api_concurrency.value()
        c.max_deletes = self.max_deletes.value()
        trash = self.trash.text().strip().rstrip("/")
        if trash:
            trash = "/" + trash.strip("/")
            if f"{trash}/".startswith(f"{c.remote_root.rstrip('/')}/"):
                raise setup.SetupError(tr(
                    "Another trash folder can't be in the synced folder. Leave it empty to use "
                    "'{name}' in there.", name=TRASH))
        c.use_remote_trash = self.use_trash.isChecked()
        c.remote_trash = trash or None
        c.webdav_door = self.door.text().strip() or None
        return c

    def save(self) -> None:
        try:
            config = self._config()
        except setup.SetupError as exc:
            self.message.setText(str(exc))
            return
        self.save_wanted.emit(config)

    def saved(self) -> None:
        self.load()
        self.message.setText(tr("Saved."))


class ProgramSettings(QWidget):
    """These are used at once. The files on disk are what counts: a desktop
    has its own settings for this, too."""

    #: Highest speed for uploads and downloads in kB/s; 0 is no limit.
    limits_changed = Signal(int, int)

    def __init__(self) -> None:
        super().__init__()
        self.login = QCheckBox(tr("Start dcache-sync when I log in"))
        self.menu = QCheckBox(tr("Show dcache-sync in the menu with applications"))
        self.error = QLabel()
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        self.error.hide()
        self.upload_limit, self.download_limit = (
            number(0, 10_000_000, tr(" kB/s")) for _ in range(2))
        speed = QHBoxLayout()
        speed.addWidget(QLabel(tr("Highest speed, for all folders together:")))
        for text, box in ((tr("Upload"), self.upload_limit),
                          (tr("Download"), self.download_limit)):
            box.setSpecialValueText(tr("no limit"))
            box.setSingleStep(100)
            box.setKeyboardTracking(False)   # not while you're still typing
            box.valueChanged.connect(self._limit_changed)
            speed.addSpacing(8)
            speed.addWidget(QLabel(text))
            speed.addWidget(box)
        speed.addStretch()
        layout = QVBoxLayout(self)
        layout.addLayout(speed)
        self.version = QLabel(tr("Version {version}", version=version()))
        self.version.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        for widget in (self.login, self.menu, self.error, self.version):
            layout.addWidget(widget)
        # clicked: only by the user, not by load().
        self.login.clicked.connect(lambda on: self._change(desktop.set_starts_at_login, on))
        self.menu.clicked.connect(lambda on: self._change(desktop.set_in_menu, on))
        if not desktop.supported():
            self.login.hide()
            self.menu.hide()
        self.load()

    def show_limits(self, upload: int, download: int) -> None:
        for box, value in ((self.upload_limit, upload), (self.download_limit, download)):
            box.blockSignals(True)
            box.setValue(value)
            box.blockSignals(False)

    def _limit_changed(self) -> None:
        lowest = SLOWEST // 1000
        upload, download = (max(box.value(), lowest) if box.value() else 0
                            for box in (self.upload_limit, self.download_limit))
        self.show_limits(upload, download)
        self.limits_changed.emit(upload, download)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.load()

    def load(self) -> None:
        self.login.setChecked(desktop.starts_at_login())
        self.menu.setChecked(desktop.in_menu())

    def _change(self, change: Callable[[bool], None], on: bool) -> None:
        self.error.hide()
        try:
            change(on)
        except OSError as exc:
            self.error.setText(str(exc))
            self.error.show()
        self.load()


class FolderSettings(QStackedWidget):
    """Unsaved changes stay when you choose another folder."""

    #: A folder and its new settings.
    save_wanted = Signal(object, object)

    def __init__(self, connect: Callable) -> None:
        super().__init__()
        self._connect = connect
        self.pages: dict[Folder, SettingsPage] = {}
        self.choose = QLabel(tr("Choose a folder at the top right to see its settings."))
        self.choose.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.addWidget(self.choose)

    def add(self, folder: Folder) -> None:
        page = self.pages[folder] = SettingsPage(folder, self._connect)
        page.save_wanted.connect(lambda config: self.save_wanted.emit(folder, config))
        self.addWidget(page)

    def remove(self, folder: Folder) -> None:
        page = self.pages.pop(folder)
        page.login.forget()
        self.removeWidget(page)
        page.deleteLater()

    def show_folder(self, folder: Optional[Folder]) -> None:
        self.setCurrentWidget(self.pages[folder] if folder in self.pages else self.choose)

    @property
    def unsaved(self) -> list[Folder]:
        return [f for f, page in self.pages.items() if page.changed]


class SettingsTab(QWidget):
    def __init__(self, connect: Callable) -> None:
        super().__init__()
        self.program = ProgramSettings()
        self.folders = FolderSettings(connect)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.program)
        layout.addWidget(self.folders, stretch=1)
