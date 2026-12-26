"""The Activity tab: what was synced, and what could not be synced."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QPushButton, QSplitter, QTreeView,
    QVBoxLayout, QWidget,
)

from dcache_sync.gui import texts
from dcache_sync.gui.folder import Folder
from dcache_sync.gui.texts import tr
from dcache_sync.progress import format_size
from dcache_sync.status import Activity

#: Remember this many changes.
MAX_ROWS = 5000


@dataclass(frozen=True)
class Row:
    cells: tuple[str, ...]
    #: The local file or folder.
    path: Optional[Path] = None
    bold: bool = False


class Rows(QAbstractTableModel):
    def __init__(self, headers: list[str], rows: tuple[Row, ...] = ()) -> None:
        super().__init__()
        self.headers = headers
        self.rows = list(rows)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation is Qt.Orientation.Horizontal:
            return self.headers[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return self.rows[index.row()].cells[index.column()]
        if role == Qt.ItemDataRole.FontRole and self.rows[index.row()].bold:
            font = QFont()
            font.setBold(True)
            return font
        return None

    def replace(self, rows: list[Row]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def add_on_top(self, rows: list[Row]) -> None:
        rows = rows[:MAX_ROWS]
        if not rows:
            return
        self.beginInsertRows(QModelIndex(), 0, len(rows) - 1)
        self.rows[:0] = rows
        self.endInsertRows()
        if len(self.rows) > MAX_ROWS:
            self.beginRemoveRows(QModelIndex(), MAX_ROWS, len(self.rows) - 1)
            del self.rows[MAX_ROWS:]
            self.endRemoveRows()


def make_list(model: Rows, widths: list[int], wide: int) -> QTreeView:
    """A list with these column widths; column ``wide`` gets the rest."""
    view = QTreeView()
    view.setModel(model)
    view.setRootIsDecorated(False)
    view.setUniformRowHeights(True)          # much faster with many rows
    view.setAlternatingRowColors(True)
    view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    header = view.header()
    header.setStretchLastSection(False)
    for column, width in enumerate(widths):
        if column == wide:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        else:
            header.resizeSection(column, width)
    view.doubleClicked.connect(lambda index: show_in_folder(model.rows[index.row()].path))
    return view


def show_in_folder(path: Optional[Path]) -> None:
    """Open the folder that a file is in, or was in."""
    if path is None:
        return
    folder = path.parent
    while not folder.is_dir() and folder != folder.parent:
        folder = folder.parent
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


def clock(when: float) -> str:
    then, now = time.localtime(when), time.localtime()
    return time.strftime("%H:%M:%S" if then[:3] == now[:3] else "%Y-%m-%d %H:%M", then)


def change_row(folder: Folder, a: Activity) -> Row:
    name = a.path
    if a.kind == "conflict":
        name = tr("{path} (your version is now {other})", path=a.path, other=a.other)
    elif a.other:
        name = f"{a.other} → {a.path}"
    return Row((clock(a.when), texts.change(a.kind), name,
                "" if a.size is None else format_size(a.size), folder.name),
               folder.root / a.path, a.kind == "conflict")


class ActivityTab(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.folders: list[Folder] = []
        self._chosen: Optional[Folder] = None
        self._shown: list = []
        #: All changes, newest first, also those that are not shown now.
        self._all: list[tuple[Folder, Row]] = []
        self.problems = Rows([tr("File"), tr("Reason"), tr("Folder")])
        self.changes = Rows([tr("Time"), tr("Change"), tr("File"), tr("Size"), tr("Folder")])
        self.problems_title = QLabel()
        self.changes_title = QLabel()
        self.newest_button = QPushButton(tr("Show newest"))
        self.problems_view = make_list(self.problems, [260, 0, 140], 1)
        self.changes_view = make_list(self.changes, [130, 170, 0, 80, 140], 2)
        self._bar = self.changes_view.verticalScrollBar()
        self.newest_button.clicked.connect(self.changes_view.scrollToTop)
        self._bar.valueChanged.connect(self._on_scroll)
        self._on_scroll(0)

        def part(title: QLabel, view: QTreeView, *extra: QWidget) -> QWidget:
            widget = QWidget()
            layout = QVBoxLayout(widget)
            layout.setContentsMargins(0, 0, 0, 0)
            top = QHBoxLayout()
            top.addWidget(title, stretch=1)
            for other in extra:
                top.addWidget(other)
            layout.addLayout(top)
            layout.addWidget(view)
            return widget
        self.problems_part = part(self.problems_title, self.problems_view)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self.problems_part)
        splitter.addWidget(part(self.changes_title, self.changes_view, self.newest_button))
        splitter.setSizes([120, 280])
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        QVBoxLayout(self).addWidget(splitter)
        self.show_folder(None)

    # ---- which folders ----

    def add(self, folder: Folder) -> None:
        self.folders.append(folder)
        folder.changed.connect(self.refresh)
        folder.activity.connect(lambda new: self._add(folder, new))
        self.show_folder(self._chosen)

    def remove(self, folder: Folder) -> None:
        self.folders.remove(folder)
        self._all = [(f, row) for f, row in self._all if f is not folder]
        self.show_folder(None if self._chosen is folder else self._chosen)

    def show_folder(self, folder: Optional[Folder]) -> None:
        """Only this one, or all."""
        self._chosen = folder
        hidden = folder is not None or len(self.folders) < 2
        self.problems_view.setColumnHidden(2, hidden)
        self.changes_view.setColumnHidden(4, hidden)
        self.changes.replace([row for f, row in self._all if folder in (None, f)])
        self._update_title()
        self._shown = []
        self.refresh()

    # ---- changes ----

    def _add(self, folder: Folder, new: list[Activity]) -> None:
        # Only the last ones: making the others would be a waste of time.
        rows = [change_row(folder, a) for a in reversed(new[-MAX_ROWS:])]
        self._all[:0] = [(folder, row) for row in rows]
        del self._all[MAX_ROWS:]
        if self._chosen not in (None, folder):
            return
        place = self._bar.value()
        self.changes.add_on_top(rows)
        if place > 0:                        # you're reading older ones: keep those in view
            self.changes_view.executeDelayedItemsLayout()
            self._bar.setValue(place + len(rows))
        self._update_title()

    def _on_scroll(self, value: int) -> None:
        self.newest_button.setVisible(value > 0)

    def _update_title(self) -> None:
        self.changes_title.setText(
            tr("Changes since the program was started") if self.changes.rows
            else tr("No changes yet since the program was started"))

    # ---- problems ----

    def refresh(self) -> None:
        folders = [f for f in self.folders if self._chosen in (None, f)]
        now = [f.problems for f in folders]
        if now == self._shown:
            return                           # keep the selection
        self._shown = now
        rows = [Row((p.path, p.reason, f.name), f.root / p.path, p.failed)
                for f in folders for p in f.problems]
        self.problems.replace(rows)
        self.problems_title.setText(tr("%n file(s) or folder(s) not synced", len(rows)))
        self.problems_part.setVisible(bool(rows))
