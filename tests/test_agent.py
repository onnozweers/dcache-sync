"""Logging in with an oidc-agent account, with a stand-in for the agent."""

from __future__ import annotations

import base64
import json
import os
import socket
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from dcache_sync import agent as module
from dcache_sync import setup
from dcache_sync.agent import AgentToken, ask_again, find_agent
from dcache_sync.cli import connect
from dcache_sync.config import Config
from dcache_sync.errors import Kind, classify


def jwt(valid: float) -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part({'exp': int(time.time() + valid)})}.x"


@pytest.fixture
def agent(monkeypatch):
    """Has a token, and renews it like oidc-agent does: only when asked for one
    that is valid longer."""
    fake = SimpleNamespace(valid=3600, error=None, renewed=0, hints=[])

    def get_access_token(account, min_valid_period=0, application_hint=""):
        fake.hints.append(application_hint)
        if fake.error:
            raise RuntimeError(fake.error)
        if fake.valid <= min_valid_period:
            fake.valid, fake.renewed = 3600, fake.renewed + 1
        return jwt(fake.valid)

    fake.get_access_token = get_access_token
    fake.starts, fake.loaded = 0, False

    def run(command, **kwargs):
        if "oidc-add" in command[0]:
            text = "The following accounts are loaded: \n" + "surf\n" * fake.loaded
            return SimpleNamespace(stdout=text)
        fake.starts += 1
        fake.error = fake.after_start
        return SimpleNamespace(stdout="")

    # Never start a real one.
    fake.after_start = None
    monkeypatch.setattr(module.shutil, "which", lambda name: "/fake/" + name)
    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module, "_service_socket", lambda: "/")
    monkeypatch.setattr(module, "_declined", set())
    monkeypatch.setitem(sys.modules, "liboidcagent", fake)
    monkeypatch.setenv("OIDC_SOCK", "/")             # exists, so nothing is searched
    return fake


@pytest.fixture
def remote(agent):
    remote = connect(Config(remote_root="/x", api="https://dcache.invalid/api/v1",
                            tokenclient="surf"))
    yield remote
    remote.close()


def test_the_agent_can_say_who_asks(agent, remote):
    # Ada asks too, without a name, but then the account is loaded already.
    assert agent.hints[0] == "dcache-sync"


def test_token_expired_while_nothing_happened(agent, remote):
    auth = remote.client.auth
    assert isinstance(auth, AgentToken) and auth is remote.api.auth
    old = auth.token = jwt(-900)
    remote.check_auth()
    assert auth.token != old


@pytest.mark.parametrize("left", [-5, 30, 100])
def test_token_almost_expired(agent, remote, left):
    agent.valid = left
    remote.check_auth()
    agent.valid = left
    remote.client.auth.headers()
    assert agent.renewed == 2


def test_connect_with_a_token_that_almost_expired(agent):
    agent.valid = 30                                 # Ada alone refuses this one
    connect(Config(remote_root="/x", api="https://dcache.invalid/api/v1",
                   tokenclient="surf")).close()
    assert agent.renewed == 1


@pytest.mark.parametrize("error, kind, text", [
    ("No account configured with that short name", Kind.AUTH, "has no account 'surf'"),
    ("invalid_grant: expired refresh token", Kind.AUTH, "invalid_grant"),
    ("could not connect to url", Kind.OFFLINE, "new token"),
    ("Received Http Status Code 503", Kind.OFFLINE, "503"),
])
def test_errors_of_the_agent(agent, remote, error, kind, text):
    agent.error = error
    with pytest.raises(Exception) as caught:
        remote.check_auth()
    assert classify(caught.value) is kind
    assert text in str(caught.value)
    agent.error = None
    remote.check_auth()                              # goes on by itself


def test_another_token_when_dcache_refused_it(agent, remote):
    # The agent thinks that it is still valid.
    assert remote.renew_login() and agent.renewed == 1
    remote.check_auth()
    assert agent.renewed == 1
    agent.error = "invalid_grant"
    with pytest.raises(Exception, match="invalid_grant"):
        remote.renew_login()
    agent.error = None
    assert not remote.renew_login()                  # there was no token to refuse


NOT_RUNNING = ("OIDC_SOCK env var not set", "Could not connect to oidc-agent: [Errno 111]")


@pytest.mark.parametrize("error", NOT_RUNNING)
def test_start_the_agent(agent, remote, error):
    agent.error = error
    remote.check_auth()
    assert agent.starts == 1
    remote.check_auth()
    assert agent.starts == 1


@pytest.mark.parametrize("error", NOT_RUNNING)
def test_the_agent_cannot_be_started(agent, remote, monkeypatch, error):
    agent.error = error
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    with pytest.raises(Exception, match="is not running") as caught:
        remote.check_auth()
    assert classify(caught.value) is Kind.AUTH and agent.starts == 0


def cancel(agent, remote) -> int:
    """The user cancels every question for the password. Returns how many there were."""
    asked = []

    def get_access_token(account, min_valid_period=0, application_hint=""):
        asked.append(account)
        raise RuntimeError("account not loaded")

    good, agent.get_access_token = agent.get_access_token, get_access_token
    for _ in range(3):
        with pytest.raises(Exception, match="oidc-add surf") as caught:
            remote.check_auth()
        assert classify(caught.value) is Kind.AUTH
    agent.get_access_token = good
    return len(asked)


def test_ask_for_the_password_once(agent, remote):
    assert not remote.login_changed()
    assert cancel(agent, remote) == 1
    assert not remote.login_changed()
    ask_again("surf")                                # "Log in..." in the window
    assert remote.login_changed()
    assert cancel(agent, remote) == 1
    assert not remote.login_changed()
    ask_again("surf")
    remote.check_auth()
    assert not remote.login_changed()


def test_go_on_when_the_user_loads_the_account(agent, remote):
    cancel(agent, remote)
    agent.loaded = True
    assert remote.login_changed()
    remote.check_auth()
    assert not remote.login_changed()


def test_setting_up_a_folder_asks_again(agent, remote, monkeypatch):
    cancel(agent, remote)
    monkeypatch.setattr(AgentToken, "validate", lambda self: self.headers())
    monkeypatch.setattr(type(remote), "stat", lambda self, rel: None)
    monkeypatch.setattr(type(remote), "username", lambda self: "x")
    config = Config(remote_root="/x", api="https://dcache.invalid/api/v1", tokenclient="surf")
    assert setup.check_connection(config, connect) == ("x", False)


def test_notice_that_the_agent_does_not_answer(agent, remote, monkeypatch, caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(module, "LONG", 0.05)
    asked, answer, ask = threading.Event(), threading.Event(), agent.get_access_token

    def slow(*args, **kwargs):
        asked.set()
        assert answer.wait(10)
        return ask(*args, **kwargs)
    agent.get_access_token = slow
    assert not module.is_slow()
    thread = threading.Thread(target=remote.check_auth)
    thread.start()
    assert asked.wait(10)
    time.sleep(0.1)
    assert module.is_slow()
    answer.set()
    thread.join(10)
    assert not module.is_slow() and "oidc-agent took" in caplog.text
    agent.get_access_token, agent.error = ask, "no account configured"
    with pytest.raises(Exception):
        remote.check_auth()
    assert not module.is_slow()


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                      # the path may be too long for a socket
    monkeypatch.setenv("TMPDIR", ".")
    monkeypatch.setenv("OIDC_SOCK", "")              # so that it is restored
    folder = tmp_path / "oidc-agent-service" / str(os.getuid())
    folder.mkdir(parents=True)
    return os.path.join("oidc-agent-service", str(os.getuid()), "oidc-agent.sock")


def test_find_agent_of_the_service(service):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(service)
        find_agent()
        assert os.path.samefile(os.environ["OIDC_SOCK"], service)


def test_ignore_a_socket_of_someone_else(service, monkeypatch):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(service)
        uid = os.getuid()
        os.symlink(str(uid), os.path.join("oidc-agent-service", str(uid + 1)))
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
        find_agent()
        assert not os.environ["OIDC_SOCK"]


def test_keep_the_agent_from_the_environment(service, monkeypatch, tmp_path):
    monkeypatch.setenv("OIDC_SOCK", str(tmp_path))
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(service)
        find_agent()
    assert os.environ["OIDC_SOCK"] == str(tmp_path)
