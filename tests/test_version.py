"""Which version this is."""

from __future__ import annotations

import json
import logging
import re
import subprocess

import pytest

import dcache_sync.version as module
from dcache_sync import __version__, cli
from dcache_sync.version import version


@pytest.fixture(autouse=True)
def forget():
    version.cache_clear()
    yield
    version.cache_clear()


@pytest.fixture
def installed(monkeypatch, tmp_path):
    """Installed by pip; returns a function to say from where."""
    monkeypatch.setattr(module, "CHECKOUT", tmp_path)

    def set_origin(origin):
        class Distribution:
            def read_text(self, name):
                assert name == "direct_url.json"
                return origin and json.dumps(origin)
        monkeypatch.setattr(module.metadata, "distribution", lambda name: Distribution())
    return set_origin


def test_installed_from_github(installed):
    installed({"url": "https://github.com/x/y.git",
               "vcs_info": {"vcs": "git", "commit_id": "0123456789abcdef"}})
    assert version() == f"{__version__} (0123456)"


@pytest.mark.parametrize("origin", [None, {"url": "file:///x", "dir_info": {}}])
def test_installed_from_elsewhere(installed, origin):
    installed(origin)
    assert version() == __version__


def test_checkout(monkeypatch, tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=x", "-c", "user.email=x@x",
                        *args], check=True, capture_output=True)
    monkeypatch.setattr(module, "CHECKOUT", tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("1")
    git("init")
    git("add", ".")
    git("commit", "-m", "x")
    before = version()
    assert re.fullmatch(re.escape(__version__) + r" \([0-9a-f]{7}\)", before)
    (tmp_path / "src/a.py").write_text("2")
    assert version() == before                       # we still run the old code
    version.cache_clear()
    assert version() == before[:-1] + " with changes)"


def test_git_does_not_work(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(module, "CHECKOUT", tmp_path)
    assert version() == __version__


def test_show_version(capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["--version"])
    assert stop.value.code == 0
    assert capsys.readouterr().out == f"dcache-sync {version()}\n"


def test_log_says_what_was_started(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    with pytest.raises(SystemExit, match="not inside"):
        cli.main(["sync", str(tmp_path)])
    assert f"Started 'sync' with dcache-sync {version()}, ADA " in caplog.text
