"""Adding a folder: fill in what belongs together, see what the first sync will
do, and only then start."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QStackedWidget, QVBoxLayout, QWidget,
)

from dcache_sync import setup
from dcache_sync.config import Config
from dcache_sync.gui import texts
from dcache_sync.gui.activity import Row, Rows, make_list
from dcache_sync.gui.browse import RemoteChooser
from dcache_sync.gui.jobs import Job
from dcache_sync.gui.login import LoginFields, error_text
from dcache_sync.gui.texts import tr
from dcache_sync.lock import FolderLock
from dcache_sync.planner import Plan
from dcache_sync.progress import format_size
from dcache_sync.setup import SetupError
from dcache_sync.sync import Syncer

#: Show at most this many files.
MAX_ROWS = 5000


class AddDialog(QDialog):
    #: The local folder; it has been set up.
    added = Signal(Path)

    def __init__(self, parent: Optional[QWidget], connect: Callable,
                 make_syncer: Callable[[Path], Syncer], existing: list[Path]) -> None:
        super().__init__(parent)
        self._connect, self._make_syncer, self._existing = connect, make_syncer, existing
        self._job: Optional[Job] = None
        self._syncer: Optional[Syncer] = None
        #: The folder that is being looked at, and whether we just set it up.
        self._root: Optional[Path] = None
        self._made = self._new_folder = False
        #: The token file of the folder that was added.
        self._used: Optional[str] = None
        self._stopped = threading.Event()
        self.setWindowTitle(tr("Add a folder"))
        self.resize(640, 420)

        self.local = QLineEdit(str(Path.home() / "dCache") if not existing else "")
        browse = QPushButton(tr("Browse…"))
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.local)
        row.addWidget(browse)
        self.login = LoginFields(connect)
        self.login.config = self._config
        self.remote = QLineEdit()
        self.remote.setPlaceholderText("/pnfs/example.org/data/homer/sync")
        self.browse_remote = QPushButton(tr("Browse…"))
        self.browse_remote.clicked.connect(self._browse_remote)
        remote_row = QHBoxLayout()
        remote_row.addWidget(self.remote)
        remote_row.addWidget(self.browse_remote)
        self.create = QCheckBox(tr("Create this folder in dCache if it doesn't exist"))
        self.hint = self._label()
        self.next_button = QPushButton(tr("Next"))
        self.next_button.setDefault(True)
        self.next_button.clicked.connect(self._next)
        cancel = QPushButton(tr("Cancel"))
        cancel.clicked.connect(self.reject)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.addRow(tr("Folder on this computer"), row)
        form.addRow(tr("Folder in dCache"), remote_row)
        form.addRow("", self.create)
        first = self._page(form, self.login, self.hint, None, cancel, self.next_button)

        self.summary = self._label()
        self.model = Rows([tr("What will happen"), tr("File"), tr("Size")])
        self.list = make_list(self.model, [170, 0, 80], 1)
        self.back_button = QPushButton(tr("Back"))
        self.back_button.clicked.connect(self._back)
        cancel = QPushButton(tr("Cancel"))
        cancel.clicked.connect(self.reject)
        self.start_button = QPushButton(tr("Start syncing"))
        self.start_button.clicked.connect(self._start)
        second = self._page(self.summary, self.list, self.back_button, None, cancel,
                            self.start_button, stretch=False)
        self.pages = QStackedWidget()
        self.pages.addWidget(first)
        self.pages.addWidget(second)
        QVBoxLayout(self).addWidget(self.pages)
        for button in self.findChildren(QPushButton):      # Enter is for these two only
            button.setAutoDefault(button in (self.next_button, self.start_button))
        self._timer = QTimer(self, interval=1000)
        self._timer.timeout.connect(self._show_progress)
        self.local.textChanged.connect(self._on_local)
        self.login.changed.connect(self._on_login)
        self._on_local()
        if existing:                         # probably the same dCache
            try:
                self.login.show_config(Config.load(existing[-1]))
            except Exception:
                pass

    @staticmethod
    def _label() -> QLabel:
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setWordWrap(True)
        return label

    @staticmethod
    def _page(*parts, stretch: bool = True) -> QWidget:
        """Things below each other, with the buttons in the last row."""
        page = QWidget()
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 0, 0, 0)
        buttons = QHBoxLayout()
        for part in parts:
            if part is None:
                buttons.addStretch()
            elif isinstance(part, QPushButton):
                buttons.addWidget(part)
            elif isinstance(part, QWidget):
                column.addWidget(part)
            else:
                column.addLayout(part)
        if stretch:
            column.addStretch()
        column.addLayout(buttons)
        return page

    # ---- the first page ----

    def _browse(self) -> None:
        name = QFileDialog.getExistingDirectory(self, tr("Folder on this computer"),
                                                self.local.text() or str(Path.home()))
        if name:
            self.local.setText(name)

    def _browse_remote(self) -> None:
        config = Config(remote_root="/")
        try:
            self.login.fill(config)
        except SetupError as exc:
            self.hint.setText(str(exc))
            return
        self.hint.clear()
        chooser = self.chooser = RemoteChooser(self, self._connect, config,
                                               self.remote.text().strip())
        chooser.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        chooser.accepted.connect(lambda: self._remote_chosen(chooser.chosen, chooser.new))
        chooser.setModal(True)
        chooser.show()

    def _remote_chosen(self, path: str, new: bool) -> None:
        self.remote.setText(path)
        self.create.setChecked(new)

    def _local_root(self) -> Path:
        text = self.local.text().strip()
        if not text:
            raise SetupError(tr("Fill in the folder on this computer."))
        root = Path(text).expanduser()
        if not root.is_absolute():
            raise SetupError(tr("Fill in the whole path of the folder on this computer."))
        root = root.resolve()
        if root in self._existing:
            raise SetupError(tr("This folder is in the list already."))
        if root.exists() and not root.is_dir():
            raise SetupError(tr("That is a file, not a folder."))
        around = setup.sync_folder_around(root)
        inside = next((r for r in self._existing if root in r.parents), None)
        if around or inside:
            raise SetupError(tr("These folders can't be inside one another: {one} and {other}.",
                                one=root, other=around or inside))
        return root

    def _known(self) -> Optional[Config]:
        """The settings, if this folder was set up before."""
        try:
            return Config.load(self._local_root())
        except Exception:
            return None

    def _on_local(self) -> None:
        config = self._known()
        if config is not None:
            self.remote.setText(config.remote_root)
            self.login.show_config(config)
            self.hint.setText(tr("This folder was set up before. Its settings are used again."))
        elif not self.remote.isEnabled():
            self.remote.clear()
            self.hint.clear()
        self.remote.setEnabled(config is None)
        self.browse_remote.setEnabled(config is None)
        self.create.setEnabled(config is None)

    def _on_login(self) -> None:
        """A macaroon is for one folder, so that is probably the one to sync."""
        if self.remote.isEnabled() and not self.remote.text().strip():
            found = self.login.macaroon
            if found is not None and (found.path != "/" or found.root != "/"):
                self.remote.setText(found.path)

    def _config(self) -> Config:
        config = self._known()
        if config is None:
            text = self.remote.text().strip()
            config = Config(remote_root="/" + text.strip("/"))
            self.login.fill(config)
            if config.remote_root == "/" and not (text and setup.whole_dcache_allowed(config)):
                raise SetupError(tr("Fill in the folder in dCache."))
        else:
            self.login.fill(config)
        return config

    def _next(self) -> None:
        try:
            root, config = self._local_root(), self._config()
        except SetupError as exc:
            self.hint.setText(str(exc))
            return
        create = self.create.isChecked() and self.create.isEnabled()
        self._root, self._made = root, not Config.path_for(root).is_file()
        self._new_folder = not root.exists()
        stopped = self._stopped = threading.Event()
        self.next_button.setEnabled(False)
        self.hint.setText(tr("Connecting…"))

        def work() -> Plan:
            _, exists = setup.check_connection(config, self._connect, create)
            if not exists:
                raise SetupError(tr("The folder {path} doesn't exist in dCache.",
                                    path=config.remote_root))
            setup.save(root, config)
            with FolderLock(root):
                syncer = self._make_syncer(root)
                try:
                    self._syncer = syncer
                    if stopped.is_set():
                        syncer.cancel()
                    return syncer.round(dry_run=True).plan
                finally:
                    self._syncer = None
                    syncer.close()
        # Cancelling while it's busy: clean up when the work has stopped.
        self._job = Job(work, self._show_plan, self._failed,
                        self._clean_up)
        self._timer.start()

    def _show_progress(self) -> None:
        syncer = self._syncer
        if syncer is not None:
            progress = syncer.progress
            self.hint.setText(tr("Looking at the files on both sides…") + (
                "\n" + texts.progress_text(progress) if progress else ""))

    def _failed(self, exc: Exception) -> None:
        self._timer.stop()
        self._job = None
        self._clean_up()
        self.next_button.setEnabled(True)
        self.hint.setText(error_text(exc))

    # ---- the second page ----

    def _show_plan(self, plan: Plan) -> None:
        self._timer.stop()
        self._job = None
        self.next_button.setEnabled(True)
        self.hint.clear()
        self.summary.setText(summary(plan))
        rows = [Row((texts.plan(a.kind), a.path if not a.source else f"{a.source} → {a.path}",
                     format_size(size_of(a)) if size_of(a) is not None else ""),
                    self._root / a.path, a.kind == "conflict")
                for a in sorted(plan.work, key=lambda a: a.kind != "conflict")[:MAX_ROWS]]
        rows += [Row((tr("Skipped: {reason}", reason=s.reason), s.path, ""),
                     self._root / s.path) for s in plan.skipped[:MAX_ROWS - len(rows)]]
        self.model.replace(rows)
        self.list.setVisible(bool(rows))
        self.pages.setCurrentIndex(1)
        self.start_button.setDefault(True)

    def _back(self) -> None:
        self._clean_up()
        self.pages.setCurrentIndex(0)

    def _start(self) -> None:
        root, self._root = self._root, None
        self._used = self._tokenfile(root)
        self.added.emit(root)
        self.accept()

    # ---- stopping ----

    @staticmethod
    def _tokenfile(root: Optional[Path]) -> Optional[str]:
        try:
            return Config.load(root).tokenfile if root is not None else None
        except Exception:
            return None

    def _clean_up(self) -> None:
        """Nothing was synced: leave the folder as it was."""
        if self._root is not None and self._made:
            setup.undo(self._root, self._new_folder)
        self._root = None

    def done(self, result: int) -> None:
        self._timer.stop()
        self.login.forget()
        # Settings that we just made are removed again, by _clean_up().
        self.login.drop_pasted(self._used or self._tokenfile(None if self._made else self._root))
        if self._job is not None:
            self._job.forget()
            self._stopped.set()
            syncer = self._syncer
            if syncer is not None:
                syncer.cancel()
        else:
            self._clean_up()
        super().done(result)


def size_of(action) -> Optional[int]:
    if action.kind == "upload":
        return action.local.size
    return action.remote.size if action.kind == "download" else None


def summary(plan: Plan) -> str:
    """What the first sync will do."""
    parts = []
    for kind, text in (("upload", "%n file(s) will be uploaded ({size})."),
                       ("download", "%n file(s) will be downloaded ({size}).")):
        actions = plan.of(kind)
        if actions:
            size = format_size(sum(size_of(a) for a in actions))
            parts.append(tr(text, len(actions), size=size))
    same = [a for a in plan.of("record") if not a.local.is_dir]
    if same:
        parts.append(tr("Already the same on both sides: %n file(s).", len(same)))
    for kinds, text in (
            (("conflict",), "Different on both sides: %n file(s). Both versions will be kept."),
            (("move_remote", "move_local"), "%n file(s) will be renamed."),
            (("delete_remote",), "%n file(s) will be deleted in dCache."),
            (("delete_local",), "%n file(s) will be moved to the trash.")):
        count = len(plan.of(*kinds))
        if count:
            parts.append(tr(text, count))
    if plan.skipped:
        parts.append(tr("%n file(s) will be skipped.", len(plan.skipped)))
    if plan.recent:
        parts.append(tr("%n file(s) changed just now, and will follow later.", len(plan.recent)))
    return "\n".join(parts) or tr("There are no files to sync yet.")
