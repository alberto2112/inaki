"""``inaki logs`` — the journalctl command line it builds and how it exits."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest
from typer.testing import CliRunner

from inaki.cli import app


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    seen: list[list[str]] = []

    def _run(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        seen.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.delenv("INAKI_REMOTE", raising=False)
    monkeypatch.setattr("inaki.cli.logs.subprocess.run", _run)
    return seen


BASE = ["journalctl", "--unit=inaki.service", "--no-pager"]


@pytest.mark.parametrize(
    ("args", "extra"),
    [
        ([], ["--lines=50"]),
        (["--lines", "5"], ["--lines=5"]),
        (["--follow"], ["--lines=50", "--follow"]),
        (["--since", "1 hour ago"], ["--since=1 hour ago"]),
        (["--since", "-1h", "--lines", "3"], ["--lines=3", "--since=-1h"]),
    ],
)
def test_builds_the_journalctl_command(
    calls: list[list[str]], args: list[str], extra: list[str]
) -> None:
    result = CliRunner().invoke(app, ["logs", *args])
    assert result.exit_code == 0, result.output
    assert calls == [BASE + extra]


def test_propagates_the_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "inaki.cli.logs.subprocess.run", lambda args, **_: subprocess.CompletedProcess(args, 3)
    )
    assert CliRunner().invoke(app, ["logs"]).exit_code == 3


def test_ctrl_c_ends_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    def _interrupt(*_: Any, **__: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("inaki.cli.logs.subprocess.run", _interrupt)
    assert CliRunner().invoke(app, ["logs", "--follow"]).exit_code == 0


def test_says_so_without_journalctl(monkeypatch: pytest.MonkeyPatch) -> None:
    def _missing(*_: Any, **__: Any) -> None:
        raise FileNotFoundError("journalctl")

    monkeypatch.setattr("inaki.cli.logs.subprocess.run", _missing)
    result = CliRunner().invoke(app, ["logs"])
    assert result.exit_code == 1
    assert "journalctl" in result.stderr


def test_rejects_remote(calls: list[list[str]]) -> None:
    result = CliRunner().invoke(app, ["--remote", "http://pi:6497", "logs"])
    assert result.exit_code == 1
    assert "--remote" in result.stderr
    assert calls == []
