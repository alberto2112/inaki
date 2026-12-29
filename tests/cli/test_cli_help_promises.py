"""What the CLI help promises is what the commands do (no daemon, scratch home)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from inaki.cli import app
from inaki.config.home import set_inaki_home

REMOTE = "http://pi:6497"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    h = tmp_path / "home"
    monkeypatch.setenv("INAKI_HOME", str(h))
    monkeypatch.delenv("INAKI_REMOTE", raising=False)
    yield h
    set_inaki_home(None)


def _run(home: Path, *args: str):
    return CliRunner().invoke(app, ["--home", str(home), *args])


@pytest.mark.parametrize(
    "args",
    [
        ["scheduler", "rm", "105"],
        ["scheduler", "run", "105"],
        ["users", "list"],
        ["knowledge", "list"],
        ["backup", "inspect"],
        ["agents", "avatar", "rm", "bot"],
        ["gateway", "fingerprint"],
        ["service", "install", "--print"],
        ["config", "show"],
        ["config", "get", "llm.model"],
        ["config", "web"],
        ["init"],
    ],
    ids=" ".join,
)
def test_a_local_command_rejects_remote_before_touching_the_home(
    home: Path, args: list[str]
) -> None:
    with patch("uvicorn.run"):  # without the check, `config web` would serve forever
        result = _run(home, "--remote", REMOTE, *args)

    assert result.exit_code == 1, result.output
    assert f"inaki {args[0]}" in result.stderr and "--remote" in result.stderr
    assert not home.exists()


def test_chat_agent_list_prints_the_agents_of_the_daemon(home: Path) -> None:
    client = MagicMock()
    client.health.return_value = True
    client.list_agents.return_value = ["dev", "general"]
    with (
        patch("inaki.cli._common.build_daemon_client", return_value=(client, MagicMock())) as build,
        patch("inaki.channels.cli.runner.run_cli") as chat,
    ):
        result = _run(home, "--remote", REMOTE, "chat", "--agent", "list")

    assert result.exit_code == 0, result.output
    assert result.stdout.split() == ["dev", "general"]
    assert build.call_args.args[1] == REMOTE
    chat.assert_not_called()


def test_scheduler_list_json_without_tasks_is_an_empty_list(home: Path) -> None:
    result = _run(home, "scheduler", "list", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []
