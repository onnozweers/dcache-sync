"""Logging in with an oidc-agent account, with a stand-in for the agent."""

from __future__ import annotations

import base64
import json
import os
import socket
import sys
import time
from types import SimpleNamespace

import pytest

from dcache_sync.agent import AgentToken, find_agent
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
    fake = SimpleNamespace(valid=3600, error=None, renewed=0)

    def get_access_token(account, min_valid_period=0):
        if fake.error:
            raise RuntimeError(fake.error)
        if fake.valid <= min_valid_period:
            fake.valid, fake.renewed = 3600, fake.renewed + 1
        return jwt(fake.valid)

    fake.get_access_token = get_access_token
    monkeypatch.setitem(sys.modules, "liboidcagent", fake)
    monkeypatch.setenv("OIDC_SOCK", "/")             # exists, so nothing is searched
    return fake


@pytest.fixture
def remote(agent):
    remote = connect(Config(remote_root="/x", api="https://dcache.invalid/api/v1",
                            tokenclient="surf"))
    yield remote
    remote.close()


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
    ("OIDC_SOCK env var not set", Kind.AUTH, "is not running"),
    ("Could not connect to oidc-agent: [Errno 111]", Kind.AUTH, "is not running"),
    ("No account configured with that short name", Kind.AUTH, "oidc-add surf"),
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
