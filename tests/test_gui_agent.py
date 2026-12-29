"""An oidc-agent account in the window."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("PySide6")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from dcache_sync import agent  # noqa: E402
from dcache_sync.config import Config  # noqa: E402
from dcache_sync.gui import window  # noqa: E402
from dcache_sync.gui.login import LoginFields  # noqa: E402
from dcache_sync.macaroon import LoginProblem  # noqa: E402
from dcache_sync.status import Phase, Status  # noqa: E402

from test_gui import wait_for  # noqa: E402
from test_gui_folders import idle, many  # noqa: E402, F401


def test_every_login_method_has_its_own_value(many):  # noqa: F811
    many(start=False)                                # makes the QApplication
    fields = LoginFields(None)

    def choose(key: str) -> str:
        fields.method.setCurrentIndex(fields.method.findData(key))
        return fields.value.text()

    fields.show_config(Config(remote_root="/x", tokenfile="/my/macaroon"))
    assert fields.value.text() == "/my/macaroon"
    assert choose("tokenclient") == ""
    fields.value.setText("surf")
    assert choose("") == "" and choose("netrc") == ""
    assert choose("tokenfile") == "/my/macaroon" and choose("tokenclient") == "surf"
    config = Config(remote_root="/x")
    fields.fill(config)
    assert (config.tokenclient, config.tokenfile, config.netrc) == ("surf", None, None)
    fields.show_config(Config(remote_root="/y", netrc=""))       # another folder
    assert fields.value.text() == choose("tokenfile") == choose("tokenclient") == ""


def test_log_in_button(many, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent, "_declined", {"surf"})
    monkeypatch.setattr(window, "LOGIN_PAUSE", 1)
    a = many("one", start=False)
    folder, card = a.folders[0], a.window.cards[0]
    config = Config.load(folder.root)
    config.tokenclient, config.netrc = "surf", None
    config.save(folder.root)
    make = folder._make_syncer

    def make_syncer(root):
        if "surf" in agent._declined:
            raise LoginProblem("The account 'surf' is not loaded")
        return make(root)

    folder._make_syncer = make_syncer
    assert card.login_button.isHidden()
    folder.start()
    assert wait_for(lambda: folder.status.phase is Phase.AUTH and not folder.running)
    assert not card.login_button.isHidden() and card.macaroon_button.isHidden()
    assert "not loaded" in card.details.text()
    card.login_button.click()
    assert not card.login_button.isEnabled()
    assert idle(folder)                              # didn't wait for the next try
    assert card.login_button.isHidden()
    assert wait_for(card.login_button.isEnabled)


def test_say_that_the_agent_does_not_answer(many, monkeypatch):  # noqa: F811
    a = many("one", start=False)
    folder, card = a.folders[0], a.window.cards[0]
    monkeypatch.setattr(agent, "is_slow", lambda: True)
    folder._set_status(Status(Phase.SYNCING))
    assert "oidc-agent" not in card.details.text()               # logs in with netrc
    folder.tokenclient = "surf"
    folder._refresh()
    assert "asking for your password" in card.details.text() and not card.details.isHidden()
    monkeypatch.setattr(agent, "is_slow", lambda: False)
    folder._refresh()
    assert "oidc-agent" not in card.details.text()
