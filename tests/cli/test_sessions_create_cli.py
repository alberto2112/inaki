"""``inaki sessions create`` — offline, over a scratch home (never the real ``~/.inaki``)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from inaki.channels.gateway.sessions import SqliteSessions
from inaki.cli import app
from inaki.config.home import set_inaki_home

GATEWAY_ON = "channels:\n  gateway:\n    enabled: true\n"


def _agent(home: Path, agent_id: str, config: str = GATEWAY_ON, tier: str = "main") -> None:
    folder = home / "agents" / tier / agent_id
    folder.mkdir(parents=True)
    (folder / "SOUL.md").write_text(f"---\nname: {agent_id}\ndescription: t\n---\nHola.\n")
    if config:
        (folder / "config.yaml").write_text(config)


def _global(home: Path, cli_user: str | None = "marta") -> None:
    text = f"workspace:\n  path: {home / 'ws'}\napp:\n  default_agent: bot\n"
    if cli_user:
        text += f"channels:\n  cli:\n    user: {cli_user}\n"
    (home / "config" / "global.yaml").write_text(text)


def _cli(home: Path, *args: str):
    return CliRunner().invoke(app, ["--home", str(home), *args])


def _create(home: Path, *args: str):
    return _cli(home, "sessions", "create", *args)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    h = tmp_path / "home"
    (h / "config").mkdir(parents=True)
    _global(h)
    _agent(h, "bot")
    _agent(h, "dev")
    _agent(h, "mudo", config="")
    monkeypatch.setenv("INAKI_HOME", str(h))
    monkeypatch.delenv("INAKI_REMOTE", raising=False)
    with patch("inaki.cli._common.build_daemon_client", side_effect=AssertionError("daemon")):
        for args in (["marta"], ["luis", "--agents", "dev"], ["ana"]):
            assert _cli(h, "users", "add", *args).exit_code == 0
        assert _cli(h, "users", "revoke", "ana").exit_code == 0
        yield h
    set_inaki_home(None)


@pytest.fixture
def ready(home: Path) -> Path:
    """The home once the daemon has created ``gateway.db``."""
    asyncio.run(SqliteSessions(home / "data" / "gateway.db").ensure_schema())
    return home


def _sessions(home: Path) -> list[dict]:
    return json.loads(_cli(home, "sessions", "list", "--json").stdout)


def test_create_saves_the_session_and_its_event(ready: Path) -> None:
    result = _create(ready, "--user", "luis", "--agent", "dev", "--title", " Viaje ", "--json")

    assert result.exit_code == 0, result.output
    created = json.loads(result.stdout)
    assert (created["usuario_id"], created["agent_id"]) == ("luis", "dev")
    assert (created["titulo"], created["tipo"], created["no_leidos"]) == ("Viaje", "persistente", 0)
    assert _sessions(ready) == [created]

    repo = SqliteSessions(ready / "data" / "gateway.db")
    [event] = asyncio.run(repo.events_since("luis", 0))
    assert event.kind == "session.created"
    assert event.payload["session"]["session_id"] == created["session_id"]
    assert event.payload["session"]["titulo"] == "Viaje"


def test_user_and_agent_come_from_the_config(ready: Path) -> None:
    result = _create(ready)

    assert result.exit_code == 0, result.output
    [session] = _sessions(ready)
    assert (session["usuario_id"], session["agent_id"], session["titulo"]) == ("marta", "bot", None)
    assert session["session_id"] in result.stdout


def test_the_agent_can_override_the_cli_user(ready: Path) -> None:
    _agent(ready, "propio", config=GATEWAY_ON + "  cli:\n    user: luis\n")
    assert _cli(ready, "users", "agents", "luis", "propio").exit_code == 0

    result = _create(ready, "--agent", "propio")

    assert result.exit_code == 0, result.output
    assert [s["usuario_id"] for s in _sessions(ready)] == ["luis"]


def test_without_any_user_the_error_names_both_ways_to_give_it(ready: Path) -> None:
    _global(ready, cli_user=None)

    result = _create(ready)

    assert result.exit_code == 1
    assert "--user" in result.stderr and "channels.cli.user" in result.stderr
    assert _sessions(ready) == []


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["--user", "nadie"], "nadie"),
        (["--user", "ana"], "revocado"),
        (["--agent", "nope"], "nope"),
        (["--agent", "sub"], "sub"),
        (["--agent", "mudo"], "channels.gateway.enabled"),
        (["--user", "luis", "--agent", "bot"], "luis"),
        (["--title", "   "], "vacío"),
        (["--title", "x" * 201], "200"),
    ],
)
def test_a_rejected_create_writes_nothing(ready: Path, args: list[str], reason: str) -> None:
    _agent(ready, "sub", tier="sub")

    result = _create(ready, *args)

    assert result.exit_code == 1, result.output
    assert result.stderr.startswith("Error: ") and reason in result.stderr
    assert _sessions(ready) == []


def test_without_gateway_db_it_fails_and_does_not_create_it(home: Path) -> None:
    result = _create(home)

    assert result.exit_code == 1
    assert "daemon" in result.stderr
    assert not (home / "data" / "gateway.db").exists()
