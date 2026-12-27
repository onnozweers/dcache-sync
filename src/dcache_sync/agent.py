"""Logging in with an oidc-agent account."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Optional

from ada.auth import TokenOidcAgentAuth

from dcache_sync.errors import ServerUnavailable
from dcache_sync.macaroon import LoginProblem

#: Seconds. The agent renews a token that is valid for less than this. (Ada
#: refuses one that expires within 60 s.)
MIN_VALID = 120
#: What the agent says when the token provider can't be reached.
UNREACHABLE = ("connect to url", "ssl cert", "timeout", "http sent 0", "http status code 5")


def find_agent() -> None:
    """Without $OIDC_SOCK, use the agent that ``oidc-agent-service`` started.

    That sets the variable only in the terminal where it was used. Programs
    that the desktop starts don't have it, at least not with Wayland.
    """
    if os.path.exists(os.environ.get("OIDC_SOCK", "")):
        return
    uid = os.getuid()
    path = Path(os.environ.get("TMPDIR") or "/tmp", "oidc-agent-service", str(uid),
                "oidc-agent.sock")
    try:
        found = path.stat()
    except OSError:
        return
    # Anyone can make files in /tmp, and tokens decide where our files go.
    if stat.S_ISSOCK(found.st_mode) and found.st_uid == uid:
        os.environ["OIDC_SOCK"] = str(path)


class AgentToken(TokenOidcAgentAuth):
    """Like Ada's, but also gets a fresh token for the check before a sync
    round: the last one may have expired if there was nothing to do for a
    while. Says what to do if the agent has no token."""

    def __init__(self, client: str) -> None:
        super().__init__(client, min_valid_period=MIN_VALID)

    def _get_token(self) -> str:
        find_agent()
        try:
            return super()._get_token()
        except Exception as exc:                 # also if the agent stops halfway
            raise self._explain(str(exc) or type(exc).__name__) from exc

    def _explain(self, message: str) -> Exception:
        low = message.lower()
        if "oidc_sock" in low or "connect to oidc-agent" in low:
            return LoginProblem("oidc-agent is not running. Start it with "
                                "'eval $(oidc-agent-service use)', and then load the account "
                                f"with 'oidc-add {self.client}'.")
        if "no account configured" in low:
            return LoginProblem(f"The account '{self.client}' is not loaded in oidc-agent. Load "
                                f"it with 'oidc-add {self.client}'. (Upper and lower case "
                                "matter; 'oidc-add -l' shows the accounts.)")
        if any(text in low for text in UNREACHABLE):
            return ServerUnavailable(f"oidc-agent can't get a new token: {message}")
        return LoginProblem(f"oidc-agent gives no token for '{self.client}': {message}")

    def validate(self, command: Optional[str] = None) -> None:
        self.token = self._get_token()
        super().validate(command)
