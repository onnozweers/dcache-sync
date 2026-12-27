"""Which dcache-sync this is.

The number alone doesn't say enough: many people install the latest commit
from GitHub. So the commit is added if it's known: from git when we run from a
checkout, or else from what pip remembers about ``pip install git+https://…``.
"""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
from functools import lru_cache
from importlib import metadata
from pathlib import Path
from typing import Optional

from dcache_sync import __version__

CHECKOUT = Path(__file__).resolve().parents[2]


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(CHECKOUT), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=5, check=True).stdout.strip()


def _commit() -> Optional[str]:
    if (CHECKOUT / ".git").exists():
        try:
            commit = _git("rev-parse", "HEAD")[:7]
            changed = _git("status", "--porcelain", "--untracked-files=no", "--", "src")
            return commit + (" with changes" if changed else "")
        except (OSError, subprocess.SubprocessError):
            return None
    try:
        origin = json.loads(metadata.distribution("dcache-sync").read_text("direct_url.json")
                            or "{}")
        return origin["vcs_info"]["commit_id"][:7]
    except (metadata.PackageNotFoundError, ValueError, KeyError):
        return None


@lru_cache(maxsize=None)
def version() -> str:
    """For example "0.2.0 (7b604f4)". Remembered, because the files may be
    updated while we run the old code."""
    commit = _commit()
    return f"{__version__} ({commit})" if commit else __version__


def details() -> str:
    """For the log: also what we depend on."""
    from ada.utils import get_version

    return f"dcache-sync {version()}, ADA {get_version()}, Python {platform.python_version()}"


class ShowVersion(argparse.Action):
    """``--version``. Unlike argparse's own, only asks git if it's needed."""

    def __init__(self, option_strings, dest, **kwargs) -> None:
        super().__init__(option_strings, dest, nargs=0, help="show the version, and stop")

    def __call__(self, parser, *args) -> None:
        print(f"dcache-sync {version()}")
        parser.exit()
