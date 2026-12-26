"""An item in the menu of the desktop, and starting when the user logs in.

For Linux desktops, which all use the same kind of files for this. They are in
the user's own folders, so no administrator is needed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

NAME = "dcache-sync"                         # also the app's name for Qt

ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <circle cx="32" cy="32" r="30" fill="#2374c6"/>
  <path d="M23 45V18M16 26l7-8 7 8M41 19v27M34 38l7 8 7-8" fill="none" stroke="#fff"
        stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>
</svg>
"""


def supported() -> bool:
    return sys.platform.startswith(("linux", "freebsd"))


def _folder(variable: str, default: str) -> Path:
    value = os.environ.get(variable, "")
    return Path(value) if os.path.isabs(value) else Path.home() / default


def menu_file() -> Path:
    return _folder("XDG_DATA_HOME", ".local/share") / f"applications/{NAME}.desktop"


def icon_file() -> Path:
    return (_folder("XDG_DATA_HOME", ".local/share")
            / f"icons/hicolor/scalable/apps/{NAME}.svg")


def autostart_file() -> Path:
    return _folder("XDG_CONFIG_HOME", ".config") / f"autostart/{NAME}.desktop"


def command() -> Path:
    """The dcache-sync-gui command of this installation."""
    return Path(sys.executable).parent / "dcache-sync-gui"


def _quoted(path: Path) -> str:
    """For ``Exec=``, which has its own rules."""
    text = str(path)
    for char in '\\"`$':
        text = text.replace(char, "\\" + char)
    # Backslashes are special for each value in the file as well.
    return '"' + text.replace("\\", "\\\\").replace("%", "%%") + '"'


def _entry(arguments: str = "", extra: str = "") -> str:
    escaped = str(command()).replace("\\", "\\\\")
    return (f"[Desktop Entry]\n"
            f"Type=Application\n"
            f"Name=dcache-sync\n"
            f"Comment=Keep folders in sync with dCache\n"
            f"Exec={_quoted(command())}{arguments}\n"
            f"TryExec={escaped}\n"           # hides it when it's uninstalled
            f"Icon={NAME}\n"
            f"Terminal=false\n"
            f"Categories=Network;FileTransfer;\n"
            f"Keywords=dCache;sync;ADA;\n"
            f"StartupWMClass={NAME}\n{extra}")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _value(path: Path, key: str) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return next((x.split("=", 1)[1].strip() for x in lines if x.startswith(f"{key}=")), "")


# ---- the menu ----

def in_menu() -> bool:
    return menu_file().is_file()


def set_in_menu(wanted: bool) -> None:
    if wanted:
        _write(icon_file(), ICON)
        _write(menu_file(), _entry())
    else:
        menu_file().unlink(missing_ok=True)
        if not autostart_file().is_file():   # which has the same icon
            icon_file().unlink(missing_ok=True)


# ---- starting at login ----

def starts_at_login() -> bool:
    path = autostart_file()
    # Desktops have their own settings for this, which change the file.
    return (path.is_file() and _value(path, "Hidden").lower() != "true"
            and _value(path, "X-GNOME-Autostart-enabled").lower() != "false")


def set_starts_at_login(wanted: bool) -> None:
    if wanted:
        _write(icon_file(), ICON)
        _write(autostart_file(), _entry(" --background", "X-GNOME-Autostart-enabled=true\n"))
    else:
        autostart_file().unlink(missing_ok=True)
        if not in_menu():
            icon_file().unlink(missing_ok=True)


def repair() -> None:
    """After dcache-sync was installed in another place: use that from now on."""
    for path, on, write in ((menu_file(), in_menu, set_in_menu),
                            (autostart_file(), starts_at_login, set_starts_at_login)):
        program = _value(path, "TryExec").replace("\\\\", "\\")
        if on() and program and not Path(program).exists() and command().exists():
            write(True)
