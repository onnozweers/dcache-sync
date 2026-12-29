"""Logging in with an oidc-agent account.

If the account is not loaded, the agent itself asks for its password as soon as
we want a token. We never see that password. When the user cancels that, we
don't ask the agent again until the user wants it (``ask_again``) or has loaded
the account: we try often, and every time there would be that window again.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from ada.auth import TokenOidcAgentAuth

from dcache_sync.errors import ServerUnavailable
from dcache_sync.macaroon import LoginProblem

logger = logging.getLogger(__name__)

#: Seconds. The agent renews a token that is valid for less than this. (Ada
#: refuses one that expires within 60 s.)
MIN_VALID = 120
#: No token is valid for this long, so the agent gets a new one.
NEW = 10 * 365 * 86400
#: What the agent says when the token provider can't be reached.
UNREACHABLE = ("connect to url", "ssl cert", "timeout", "http sent 0", "http status code 5")

# For all folders together. The lock is also held while the agent waits for the
# password, so that it isn't asked for every folder.
_lock = threading.Lock()
_declined: set[str] = set()
_retries = 0
#: Since when the agent is busy with our question (``time.monotonic()``).
_asked: Optional[float] = None

#: Seconds. If the agent takes longer, it's probably waiting for the user.
LONG = 30


def is_slow() -> bool:
    """Whether we have been waiting for the agent for a while. There is no time
    limit: the user may have to look up the password."""
    asked = _asked
    return asked is not None and time.monotonic() - asked >= LONG


def ask_again(client: Optional[str]) -> None:
    """The user wants to log in, so the agent may ask for the password (again)."""
    global _retries
    _declined.discard(client or "")
    _retries += 1


def _service_socket() -> Optional[str]:
    uid = os.getuid()
    path = Path(os.environ.get("TMPDIR") or "/tmp", "oidc-agent-service", str(uid),
                "oidc-agent.sock")
    try:
        found = path.stat()
    except OSError:
        return None
    # Anyone can make files in /tmp, and tokens decide where our files go.
    return str(path) if stat.S_ISSOCK(found.st_mode) and found.st_uid == uid else None


def find_agent() -> None:
    """Without $OIDC_SOCK, use the agent that ``oidc-agent-service`` started.

    That sets the variable only in the terminal where it was used. Programs
    that the desktop starts don't have it, at least not with Wayland.
    """
    if os.path.exists(os.environ.get("OIDC_SOCK", "")):
        return
    if path := _service_socket():
        os.environ["OIDC_SOCK"] = path


def start_agent() -> bool:
    """Start an agent, or use the one that oidc-agent-service has started. It
    keeps running after we stop, for other programs."""
    command = shutil.which("oidc-agent-service")
    if command is None:
        return False
    try:
        subprocess.run([command, "use"], stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Can't start oidc-agent: %s", exc)
        return False
    path = _service_socket()
    if path is None:
        return False
    os.environ["OIDC_SOCK"] = path
    logger.info("Started oidc-agent.")
    return True


def _not_running(message: str) -> bool:
    return "OIDC_SOCK" in message or "connect to oidc-agent" in message.lower()


class AgentToken(TokenOidcAgentAuth):
    """Like Ada's, but also gets a fresh token for the check before a sync
    round: the last one may have expired if there was nothing to do for a
    while. Says what to do if the agent has no token."""

    def __init__(self, client: str) -> None:
        #: The value of _retries when it went wrong.
        self._failed: Optional[int] = None
        super().__init__(client, min_valid_period=MIN_VALID,
                         application_hint="dcache-sync")     # shown to the user

    def _get_token(self, valid: int = MIN_VALID) -> str:
        with _lock:
            retries = _retries
            try:
                token = self._ask(valid)
            except Exception as exc:             # also if the agent stops halfway
                self._failed = retries
                message = str(exc) or type(exc).__name__
                if "account not loaded" in message.lower():      # cancelled, or no screen
                    _declined.add(self.client)
                raise self._explain(message) from exc
            self._failed = None
            return token

    def _ask(self, valid: int) -> str:
        find_agent()
        if self.client in _declined:
            if not self._loaded():
                raise LoginProblem("account not loaded")
            _declined.discard(self.client)
        options = {**self.token_options, "min_valid_period": valid}
        try:
            return self._get_from_agent(options)
        except Exception as exc:
            if not (_not_running(str(exc)) and start_agent()):
                raise
        return self._get_from_agent(options)

    def _get_from_agent(self, options: dict) -> str:
        global _asked
        _asked = time.monotonic()
        try:
            return self.agent.get_access_token(self.client, **options)
        finally:
            if is_slow():
                logger.info("oidc-agent took %d s to answer.", time.monotonic() - _asked)
            _asked = None

    def _loaded(self) -> bool:
        """Whether the agent can give a token without asking for the password."""
        try:
            result = subprocess.run(["oidc-add", "--loaded"], stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return False
        return self.client in (line.strip() for line in result.stdout.splitlines())

    def changed(self) -> bool:
        """Whether it makes sense to try again now, after it went wrong."""
        if self._failed is None:
            return False
        return self._failed != _retries or self.client in _declined and self._loaded()

    def renew(self) -> bool:
        """dCache refused the token, so get another one. The agent itself goes
        by the clock of this computer. That may be slow, for instance in a
        virtual machine that has slept, and then the agent keeps a token that
        has expired. False if the agent didn't give a token in the first place."""
        if self._failed is not None:
            return False
        self.token = self._get_token(NEW)
        return True

    def _explain(self, message: str) -> Exception:
        low = message.lower()
        if _not_running(message):
            return LoginProblem("oidc-agent is not running. Start it with "
                                "'eval $(oidc-agent-service use)', and then load the account "
                                f"with 'oidc-add {self.client}'.")
        if "account not loaded" in low:
            return LoginProblem(f"The account '{self.client}' is not loaded in oidc-agent. Load "
                                f"it with 'oidc-add {self.client}'.")
        if "no account configured" in low:
            return LoginProblem(f"oidc-agent has no account '{self.client}'. (Upper and lower "
                                "case matter; 'oidc-add -l' shows the accounts.)")
        if any(text in low for text in UNREACHABLE):
            return ServerUnavailable(f"oidc-agent can't get a new token: {message}")
        return LoginProblem(f"oidc-agent gives no token for '{self.client}': {message}")

    def validate(self, command: Optional[str] = None) -> None:
        self.token = self._get_token()
        super().validate(command)
