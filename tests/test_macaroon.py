"""Logging in with a macaroon from a file."""

from __future__ import annotations

import base64
import os
import time
from types import SimpleNamespace

import pytest

from dcache_sync import setup
from dcache_sync.cli import main
from dcache_sync.config import Config
from dcache_sync.errors import Kind, classify
from dcache_sync.macaroon import NEEDED, LoginProblem, TokenFile, check, load, parse
from dcache_sync.outage import Outage
from dcache_sync.remote import AdaRemote

ALL = "activity:" + ",".join(NEEDED)


def before(seconds: float) -> str:
    # With nanoseconds, like dCache.
    return time.strftime("before:%Y-%m-%dT%H:%M:%S.123456789Z", time.gmtime(time.time() + seconds))


def make(*caveats: str) -> str:
    lines = ["location Optional.empty", "identifier abc", "cid iid:XyZ",
             "cid id:1000;1000;manager", *("cid " + c for c in caveats)]
    data = b"".join(b"%04x%s\n" % (len(line) + 5, line.encode()) for line in lines)
    data += b"%04xsignature " % (4 + 10 + 33) + bytes(range(32)) + b"\n"
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def write(path, token: str) -> str:
    """Replace the file, like someone who pastes a new macaroon."""
    new = path.with_name("new")
    new.write_text(token)
    new.chmod(0o600)
    os.replace(new, path)
    return str(path)


# ---- reading a macaroon ----

def test_what_a_macaroon_allows():
    m = parse(make(before(3600), "path:/data/x", ALL))
    assert m.path == "/data/x" and m.root == "/" and m.activities == set(NEEDED)
    assert m.expires == pytest.approx(time.time() + 3600, abs=2)
    assert m.covers("/data/x") and m.covers("/data/x/y")
    assert not m.covers("/data") and not m.covers("/data/xy") and not m.covers("/")
    everything = parse(make())
    assert everything.covers("/") and everything.activities is None and everything.expires is None


def test_all_restrictions_apply():
    m = parse(make(before(3600), "path:/data", ALL, "path:/x", "activity:LIST,DOWNLOAD",
                   before(60)))
    assert m.path == "/data/x" and m.activities == {"LIST", "DOWNLOAD"}
    assert m.expires == pytest.approx(time.time() + 60, abs=2)


@pytest.mark.parametrize("caveats, root, path", [
    (["root:/data"], "/data", "/"),
    (["root:/data", "path:/x"], "/data", "/x"),
    (["path:/data/x", "root:/data"], "/data", "/x"),
    (["path:/data", "root:/data/x"], "/data/x", "/"),
    (["root:/data", "root:/x"], "/data/x", "/"),
])
def test_root(caveats, root, path):
    m = parse(make(*caveats))
    assert (m.root, m.path) == (root, path)


@pytest.mark.parametrize("token", ["", "x", "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjF9.c2ln", "ÿ",
                                   make(ALL)[:60]])
def test_not_a_macaroon(token):
    assert parse(token) is None
    check(token, "/data")                    # dCache decides


def test_check():
    check(make("path:/data", ALL), "/data", "/data/trash")
    with pytest.raises(LoginProblem, match="doesn't allow UPLOAD, DELETE, MANAGE,"):
        check(make("activity:DOWNLOAD,LIST"), "/data")
    with pytest.raises(LoginProblem, match="is for the dCache folder '/data/x'"):
        check(make("path:/data/x", ALL), "/data")
    check(make("root:/data", ALL), "/")
    # The WebDAV door would put files in /data/data.
    with pytest.raises(LoginProblem, match="'/data' is called '/'"):
        check(make("root:/data", ALL), "/data")
    with pytest.raises(LoginProblem) as caught:
        check(make("path:/other", ALL), "/data")
    assert classify(caught.value) is Kind.AUTH


# ---- the file ----

def used(auth: TokenFile) -> str:
    return auth.headers()["Authorization"].removeprefix("Bearer ")


def test_a_new_token_is_used_at_once(tmp_path):
    one, two = make(before(3600), ALL), make(before(7200), ALL)
    auth = TokenFile(write(tmp_path / "m", one))
    assert used(auth) == one and not auth.changed()
    write(tmp_path / "m", f"[share]\nbearer_token = {two}\n")          # rclone's format
    assert auth.changed()
    assert used(auth) == two and not auth.changed()


def test_without_a_new_token_the_old_one_is_kept(tmp_path):
    path = tmp_path / "m"
    token = make(before(3600), ALL)
    auth = TokenFile(write(path, token))
    path.unlink()
    assert used(auth) == token and not auth.changed()
    write(path, "")
    assert used(auth) == token


def test_a_file_without_one_whole_token_is_not_used_yet(tmp_path):
    path = tmp_path / "m"
    old, new = make(before(3600), ALL), make(before(7200), ALL)
    auth = TokenFile(write(path, old))
    for text in ("[share]\nurl = https://x", f"{old}\n{new}\n"):
        write(path, text)
        assert used(auth) == old and not auth.changed()
        assert load(str(path)) is None
    write(path, new)
    assert used(auth) == new and load(str(path)).expires


def test_a_token_that_does_not_fit_is_never_used(tmp_path):
    path = tmp_path / "m"
    good, narrow = make(before(3600), "path:/data", ALL), make(before(3600), "path:/data/x", ALL)
    auth = TokenFile(write(path, good))
    auth.require("/data")
    write(path, narrow)
    for _ in range(2):
        with pytest.raises(LoginProblem, match="/data/x"):
            auth.headers()
    assert not auth.changed()                # so it isn't tried again and again
    write(path, good)
    assert auth.changed() and used(auth) == good


def test_a_file_that_others_can_read_is_refused(tmp_path):
    path = tmp_path / "m"
    auth = TokenFile(write(path, make(before(3600), ALL)))
    path.chmod(0o644)
    with pytest.raises(LoginProblem, match="world readable"):
        auth.headers()
    path.chmod(0o600)
    assert auth.changed()
    auth.headers()


def test_expired(tmp_path):
    path = tmp_path / "m"
    auth = TokenFile(write(path, make(before(3600), ALL, before(-5))))
    with pytest.raises(LoginProblem, match="expired on .* Ask for a new one"):
        auth.validate()
    write(path, make(before(3600), ALL))
    auth.validate()


# ---- in the sync ----

def remote_with(path, root="/data", **kwargs) -> AdaRemote:
    return AdaRemote(SimpleNamespace(_api=None, auth=TokenFile(str(path)),
                                     close=lambda: None), root, **kwargs)


def test_the_remote_checks_the_macaroon(tmp_path):
    write(tmp_path / "m", make(before(3600), "path:/data", ALL))
    remote_with(tmp_path / "m").check_auth()
    with pytest.raises(LoginProblem, match="'/trash'"):
        remote_with(tmp_path / "m", trash="/trash").check_auth()
    with pytest.raises(LoginProblem):
        remote_with(tmp_path / "m", root="/").check_auth()


def test_waiting_ends_when_there_is_a_new_token(tmp_path):
    write(tmp_path / "m", make(before(-5), ALL))
    remote = remote_with(tmp_path / "m")
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds
        if 20 <= now[0] < 20 + seconds:
            write(tmp_path / "m", make(before(3600), ALL))

    outage = Outage(lambda: True, wake=remote.login_changed, clock=lambda: now[0], sleep=sleep)
    assert outage.wait("Refused.", "auth", 300)
    assert now[0] < 40
    remote.check_auth()


def test_setup_refuses_before_asking_dcache(tmp_path):
    write(tmp_path / "m", make(before(3600), "path:/data/x", ALL))
    with pytest.raises(LoginProblem, match="/data/x"):
        setup.check_connection(Config(remote_root="/data"),
                               lambda c: remote_with(tmp_path / "m"))


def test_setup_says_that_the_folder_must_exist():
    from ada.exceptions import AdaForbiddenError

    def mkdir(rel):
        raise AdaForbiddenError("Permission denied")
    remote = SimpleNamespace(check_auth=lambda: None, check_door=lambda: None,
                             stat=lambda rel: None, mkdir=mkdir, close=lambda: None)
    with pytest.raises(setup.SetupError, match="exists already"):
        setup.check_connection(Config(remote_root="/data"), lambda c: remote, create=True)


def test_init_shows_a_short_message(tmp_path, capsys):
    api = "https://dcache.example.org:3880/api/v1"
    for token, message in ((make(before(3600), "activity:LIST"), "doesn't allow DOWNLOAD"),
                           (make(before(-5), ALL), "Ask for a new one")):
        name = write(tmp_path / "m", token)
        assert main(["init", str(tmp_path / "local"), "/data", "--api", api,
                     "--tokenfile", name]) == 2
        err = capsys.readouterr().err
        assert message in err and "Traceback" not in err and token not in err
    assert not (tmp_path / "local").exists()


def test_events_in_the_root_of_a_chroot_macaroon():
    from dcache_sync.watch import RemoteEvents

    events = SimpleNamespace(remote=SimpleNamespace(root="/"))
    assert RemoteEvents._rel(events, "/") == "" and RemoteEvents._rel(events, "/a/b") == "a/b"
    events.remote.root = "/x"
    assert [RemoteEvents._rel(events, p) for p in ("/x", "/x/a", "/xy")] == ["", "a", None]
