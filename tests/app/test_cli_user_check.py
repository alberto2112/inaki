"""``channels.cli.user`` nombra a un usuario registrado (``user-data-layout``): si no
existe, el CLI hablaría con una identidad que nadie más usa. El arranque lo dice."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from inaki.app.runtime import warn_unknown_cli_users
from inaki.channels.cli.config import CliChannelConfig


class _Store:
    def __init__(self, *known: str) -> None:
        self._known = set(known)

    async def get_user(self, user_id: str):
        return SimpleNamespace(id=user_id) if user_id in self._known else None


def _agent(agent_id: str, user: str | None):
    channels = {"cli": CliChannelConfig(user=user)} if user is not None else {}
    return SimpleNamespace(id=agent_id, channels=channels)


async def test_an_unregistered_cli_user_is_an_error(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger="inaki.app.runtime"):
        await warn_unknown_cli_users([_agent("inaki", "albert")], _Store("alberto"))

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert "inaki" in message and "albert" in message and "inaki users add" in message


async def test_a_registered_or_absent_cli_user_says_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="inaki.app.runtime"):
        await warn_unknown_cli_users(
            [_agent("inaki", "alberto"), _agent("anacleto", None)], _Store("alberto")
        )

    assert caplog.records == []


async def test_a_store_failure_does_not_abort(caplog: pytest.LogCaptureFixture) -> None:
    class _Broken:
        async def get_user(self, user_id: str):
            raise OSError("disco")

    with caplog.at_level(logging.ERROR, logger="inaki.app.runtime"):
        await warn_unknown_cli_users([_agent("inaki", "alberto")], _Broken())

    assert any("channels.cli.user" in r.getMessage() for r in caplog.records)
