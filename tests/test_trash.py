"""The trash in dCache and on this computer."""

from __future__ import annotations

import threading
from datetime import date
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from ada.exceptions import AdaAPIError, AdaAuthenticationError, AdaNotFoundError
from ada.services.namespace import NamespaceService

from dcache_sync import cli, trash
from dcache_sync.config import OWN_FILES, Config
from dcache_sync.errors import Stopped
from dcache_sync.remote import AdaRemote
from dcache_sync.sync import Syncer

from fake_remote import FakeRemote

TODAY = date.today().isoformat()


class Namespace:
    """dCache's namespace API: only paths, with True for a folder."""

    base_url = "https://x/api/v1"

    def __init__(self, *files):
        self.paths = {"/": True, "/box": True}
        for path in files:
            for i in range(2, path.count("/") + 1):
                self.paths["/".join(path.split("/")[:i])] = True
            self.paths[path] = False
        self.mkdirs, self.lock = [], threading.Lock()

    @staticmethod
    def _path(endpoint):
        return unquote(endpoint[len("namespace/"):])

    def get(self, endpoint, params=None):
        path = self._path(endpoint)
        with self.lock:
            if path not in self.paths:
                raise AdaNotFoundError(path)
            children = [{"fileName": p.rpartition("/")[2], "size": 5,
                         "fileType": "DIR" if self.paths[p] else "REGULAR"}
                        for p in self.paths if p != "/" and (p.rpartition("/")[0] or "/") == path]
            return {"fileType": "DIR" if self.paths[path] else "REGULAR", "children": children}

    def post(self, endpoint, json):
        path = self._path(endpoint)
        with self.lock:
            if json["action"] == "mkdir":
                new = f"{path.rstrip('/')}/{json['name']}"
                if path not in self.paths or new in self.paths:
                    raise AdaAPIError("no", 400)
                self.mkdirs.append(new)
                self.paths[new] = True
                return
            target = json["destination"]
            if path not in self.paths:
                raise AdaNotFoundError(path)
            assert target not in self.paths                    # dCache would overwrite it
            if target.rpartition("/")[0] not in self.paths:
                raise AdaAPIError("No such directory", 400)
            self.paths[target] = self.paths.pop(path)

    def delete(self, endpoint):
        path = self._path(endpoint)
        with self.lock:
            if path not in self.paths:
                raise AdaNotFoundError(path)
            if any(p.startswith(path + "/") for p in self.paths):
                raise AdaAPIError("Directory is not empty", 400)
            del self.paths[path]

    @property
    def files(self):
        return sorted(p for p, is_dir in self.paths.items() if not is_dir)


def remote_for(api, **options):
    config = Config(remote_root="/box", **options)
    client = SimpleNamespace(_api=api, namespace=NamespaceService(api), close=lambda: None)
    return AdaRemote(client, "/box", trash=config.trash_folder)


# ---- moving files to it ----

def test_it_is_used_unless_the_user_does_not_want_it(tmp_path):
    assert Config("/box").trash_folder == "/box/.dcache-sync-trash"
    assert Config("/").trash_folder == "/.dcache-sync-trash"
    assert Config("/box", remote_trash="/t").trash_folder == "/t"
    assert Config("/box", remote_trash="/t", use_remote_trash=False).trash_folder is None
    # The settings of an earlier version.
    Config.path_for(tmp_path).parent.mkdir()
    Config.path_for(tmp_path).write_text('{"remote_root": "/box", "remote_trash": null}')
    assert Config.load(tmp_path).trash_folder == "/box/.dcache-sync-trash"


def test_files_go_to_the_trash_with_their_folders():
    api = Namespace("/box/a", "/box/d/e/f")
    remote = remote_for(api)
    remote.delete("a")
    remote.delete("d/e/f")
    remote.delete("d/e", is_dir=True)
    t = f"/box/.dcache-sync-trash/{TODAY}"
    assert api.files == [f"{t}/a", f"{t}/d/e/f"] and "/box/d/e" not in api.paths


def test_the_same_name_again():
    api = Namespace("/box/a")
    remote = remote_for(api)
    for _ in range(3):
        api.paths["/box/a"] = False
        remote.delete("a")
    assert len(api.files) == 3 and all(f"/{TODAY}/a" in p for p in api.files)


def test_each_folder_is_made_once():
    api = Namespace(*[f"/box/d{i % 5}/s/{i}" for i in range(100)])
    remote = remote_for(api)
    threads = [threading.Thread(target=remote.delete, args=(f"d{i % 5}/s/{i}",))
               for i in range(100)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(api.files) == 100 and all("trash" in p for p in api.files)
    assert len(api.mkdirs) == len(set(api.mkdirs)) == 2 + 5 + 5


@pytest.mark.parametrize("second", ["d/b", "other/b"])
def test_the_trash_was_emptied_meanwhile(second):
    api = Namespace("/box/d/a", f"/box/{second}")
    remote = remote_for(api)
    remote.delete("d/a")
    api.paths = {p: v for p, v in api.paths.items() if "trash" not in p}
    remote.delete(second)
    assert api.files == [f"/box/.dcache-sync-trash/{TODAY}/{second}"]


def test_never_delete_if_the_trash_does_not_work():
    api = Namespace("/box/a")
    remote = remote_for(api)
    real = api.post
    api.post = lambda endpoint, json: (_ for _ in ()).throw(AdaAPIError("disk full", 507))
    with pytest.raises(Exception):
        remote.delete("a")
    assert api.files == ["/box/a"]
    api.post = real
    remote.delete("a")
    assert api.files == [f"/box/.dcache-sync-trash/{TODAY}/a"]


def test_another_trash_folder_and_none():
    api = Namespace("/box/a", "/box/b")
    remote_for(api, remote_trash="/my/trash").delete("a")
    remote_for(api, use_remote_trash=False).delete("b")
    assert api.files == [f"/my/trash/{TODAY}/a"]


def test_the_trash_is_never_synced(tmp_path):
    (tmp_path / "box").mkdir()
    config = Config("/box", ignore=[], settle_time=0)          # changed by hand
    config.save(tmp_path / "box")
    remote = FakeRemote()
    remote.write(f".dcache-sync-trash/{TODAY}/a", b"x")
    remote.write("b", b"x")
    syncer = Syncer(tmp_path / "box", config, remote)
    try:
        syncer.round()
    finally:
        syncer.close()
    assert (tmp_path / "box" / "b").exists()
    assert not (tmp_path / "box" / ".dcache-sync-trash").exists()
    assert ".dcache-sync-*" in OWN_FILES


# ---- emptying it ----

@pytest.fixture
def full():
    return Namespace("/box/keep", "/box/.dcache-sync-trash/1/a", "/box/.dcache-sync-trash/2/d/b")


def test_empty_in_dcache(full):
    remote, seen = remote_for(full), []
    found = trash.look_in_dcache(remote)
    assert (len(found.files), found.size) == (2, 10)
    full.paths["/box/.dcache-sync-trash/2/new"] = False        # nobody agreed to this
    result = trash.empty_in_dcache(remote, found, lambda: seen.append(1))
    assert (result.deleted, result.failed) == (2, 0) and len(seen) >= 2
    assert full.files == ["/box/.dcache-sync-trash/2/new", "/box/keep"]
    found = trash.look_in_dcache(remote)
    trash.empty_in_dcache(remote, found)
    assert sorted(full.paths) == ["/", "/box", "/box/keep"]
    assert not trash.look_in_dcache(remote).files              # there is no folder


def test_only_the_trash_is_emptied(full):
    for path in ("keep", ".dcache-sync-trash2/x", ""):
        with pytest.raises(ValueError):
            trash.empty_in_dcache(remote_for(full), trash.Found(files=[path]))
    assert "/box/keep" in full.paths


def test_errors_while_emptying(full):
    remote = remote_for(full)
    found = trash.look_in_dcache(remote)
    real = remote.discard

    def discard(path, error=AdaAPIError("denied", 403)):
        if path.endswith("/a"):
            raise error
        real(path)
    remote.discard = discard
    result = trash.empty_in_dcache(remote, found)
    assert (result.deleted, result.failed, result.message) == (1, 1, "denied")
    remote.discard = lambda path: discard(path, AdaAuthenticationError("expired"))
    with pytest.raises(AdaAuthenticationError):
        trash.empty_in_dcache(remote, found)
    remote.cancelled.set()
    with pytest.raises(Stopped):
        trash.empty_in_dcache(remote, found)


def test_empty_on_this_computer(tmp_path):
    assert not trash.look_on_computer(tmp_path).files
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    folder = tmp_path / ".dcache-sync" / "trash" / TODAY / "d"
    folder.mkdir(parents=True)
    (folder / "a").write_text("12345")
    (folder / "link").symlink_to(outside)
    found = trash.look_on_computer(tmp_path)
    assert len(found.files) == 2
    (folder.parent / "new").write_text("x")
    assert trash.empty_on_computer(found).deleted == 2
    assert (outside / "keep").exists() and (folder.parent / "new").exists()
    assert not folder.exists()


def test_the_command(tmp_path, monkeypatch, capsys):
    root = tmp_path / "box"
    (root / ".dcache-sync" / "trash").mkdir(parents=True)
    (root / ".dcache-sync" / "trash" / "a").write_text("x")
    Config("/x").save(root)
    remote = FakeRemote()
    remote.write(".dcache-sync-trash/1/b", b"x" * 2000)
    monkeypatch.setattr(cli, "connect", lambda config: remote)
    assert cli.main(["trash", str(root)]) == 0
    assert "In dCache: 1 file(s), 2.0 kB" in capsys.readouterr().out and remote.files
    assert cli.main(["trash", str(root), "--empty"]) == 0
    assert "2 file(s) deleted." in capsys.readouterr().out
    assert not remote.files and not (root / ".dcache-sync" / "trash").exists()
