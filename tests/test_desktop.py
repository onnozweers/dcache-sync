"""The item in the menu, starting at login, and starting without a window."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dcache_sync.gui import desktop

pytestmark = pytest.mark.skipif(not desktop.supported(), reason="only for Linux desktops")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return tmp_path


def files(home):
    return sorted(p.name for p in home.rglob("*") if p.is_file())


def test_menu_and_autostart(home):
    assert not desktop.in_menu() and not desktop.starts_at_login()
    desktop.set_in_menu(True)
    desktop.set_starts_at_login(True)
    assert desktop.in_menu() and desktop.starts_at_login()
    assert files(home) == ["dcache-sync.desktop", "dcache-sync.desktop", "dcache-sync.svg"]
    assert "--background" in desktop.autostart_file().read_text()
    assert "--background" not in desktop.menu_file().read_text()
    desktop.set_in_menu(False)
    assert not desktop.in_menu() and desktop.icon_file().exists()   # still used
    desktop.set_starts_at_login(False)
    desktop.set_starts_at_login(False)
    assert files(home) == []


@pytest.mark.parametrize("line", ["Hidden=true", "X-GNOME-Autostart-enabled=false"])
def test_switched_off_in_the_settings_of_the_desktop(home, line):
    desktop.set_starts_at_login(True)
    path = desktop.autostart_file()
    key = line.split("=")[0]
    lines = [x for x in path.read_text().splitlines() if not x.startswith(key)]
    path.write_text("\n".join([*lines, line]) + "\n")
    assert not desktop.starts_at_login()
    desktop.set_starts_at_login(True)
    assert desktop.starts_at_login()


@pytest.mark.parametrize("folder", ["plain", "with space", 'x"$`\\%f'])
def test_valid_files(home, folder, monkeypatch):
    program = home / folder / "dcache-sync-gui"
    monkeypatch.setattr(desktop, "command", lambda: program)
    desktop.set_in_menu(True)
    desktop.set_starts_at_login(True)
    # As the desktop reads it: first the escapes of the file, then the quotes.
    value = desktop._value(desktop.menu_file(), "Exec").replace("\\\\", "\\")
    assert value[0] == value[-1] == '"'
    assert re.sub(r"\\(.)", r"\1", value[1:-1]).replace("%%", "%") == str(program)
    if shutil.which("desktop-file-validate"):
        for path in (desktop.menu_file(), desktop.autostart_file()):
            r = subprocess.run(["desktop-file-validate", str(path)], capture_output=True,
                               text=True)
            assert r.returncode == 0 and "error" not in r.stdout, r.stdout


def test_installed_in_another_place(home, monkeypatch):
    old, new = home / "old" / "gui", home / "new" / "gui"
    for path in (old, new):
        path.parent.mkdir()
        path.touch()
    monkeypatch.setattr(desktop, "command", lambda: old)
    desktop.set_in_menu(True)
    monkeypatch.setattr(desktop, "command", lambda: new)
    desktop.repair()
    assert str(old) in desktop.menu_file().read_text()      # both exist: leave it
    old.unlink()
    desktop.repair()
    assert str(new) in desktop.menu_file().read_text() and not desktop.starts_at_login()


def test_options(home):
    """They work without PySide6."""
    def run(option):
        return subprocess.run([sys.executable, "-m", "dcache_sync.gui.app", option],
                              env=dict(os.environ), capture_output=True, text=True, timeout=20)
    assert run("--add-to-menu").returncode == 0 and desktop.in_menu()
    assert f"Exec=\"{Path(sys.executable).parent}" in desktop.menu_file().read_text()
    desktop.set_starts_at_login(True)
    assert "Removed" in run("--remove-from-menu").stdout and files(home) == []


# ---- in the window ----

def test_checkboxes(home):
    pytest.importorskip("PySide6")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from dcache_sync.gui.settings import ProgramSettings
    QApplication.instance() or QApplication([])
    w = ProgramSettings()
    assert not w.login.isChecked() and not w.menu.isChecked()
    w.login.click()
    assert desktop.starts_at_login() and w.login.isChecked()
    desktop.set_starts_at_login(False)       # in the settings of the desktop
    w.show()
    assert not w.login.isChecked()
    (home / "config").rename(home / "gone")
    (home / "config").touch()                # it can't be made now
    w.login.click()
    assert not w.login.isChecked() and w.error.text()


@pytest.mark.parametrize("tray_comes", [True, False])
def test_start_without_a_window(home, monkeypatch, tray_comes):
    """At login, the tray may be there later than we are."""
    pytest.importorskip("PySide6")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtCore import QObject, QSettings
    from PySide6.QtWidgets import QApplication, QSystemTrayIcon

    from dcache_sync.gui import app as app_module
    from test_gui import wait_for

    QApplication.instance() or QApplication([])
    available = []
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable",
                        staticmethod(lambda: bool(available)))
    monkeypatch.setattr(app_module, "TRAY_TRIES", 2)
    a = app_module.App(None, None, QSettings(str(home / "x.ini"), QSettings.Format.IniFormat),
                       background=True)
    a.build()
    keep = QObject()
    a.qt = keep
    a._wait_for_tray()
    assert a.tray is None and not a.window.isVisible()
    if tray_comes:
        available.append(True)
        assert wait_for(lambda: a.tray is not None)
        assert a.window.has_tray and not a.window.isVisible()
    else:
        assert wait_for(lambda: a.window.isVisible()) and a.window.isMinimized()
    a._tray_timer.stop()
    a.window.hide()
