"""``inaki daemon`` sin agentes sirve el primer arranque en vez de salir."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from inaki.cli import app
from inaki.cli import daemon as daemon_module
from inaki.config.home import set_inaki_home


@pytest.fixture
def home(tmp_path: Path):
    h = tmp_path / "inaki-home"
    yield h
    set_inaki_home(None)
    os.environ.pop("INAKI_HOME", None)


@pytest.fixture
def calls(monkeypatch) -> list[str]:
    seen: list[str] = []

    def fake_bootstrap(*a: object, **k: object) -> tuple[int, int]:
        seen.append("bootstrap")
        return (1, 2)

    monkeypatch.setattr(daemon_module, "bootstrap", fake_bootstrap)
    monkeypatch.setattr(daemon_module, "run_daemon_mode", lambda *a, **k: seen.append("daemon"))
    return seen


def _daemon(home: Path):
    return CliRunner().invoke(app, ["--home", str(home), "daemon"])


def test_unconfigured_daemon_runs_first_run_then_the_normal_start(home, calls, monkeypatch):
    monkeypatch.setattr(daemon_module, "needs_first_run", lambda *a: True)
    monkeypatch.setattr(
        daemon_module, "run_first_run", lambda *a: calls.append("first_run") or True
    )
    result = _daemon(home)
    assert result.exit_code == 0, result.output
    assert calls == ["first_run", "bootstrap", "daemon"]


def test_stopped_before_being_configured_exits_clean_without_starting(home, calls, monkeypatch):
    monkeypatch.setattr(daemon_module, "needs_first_run", lambda *a: True)
    monkeypatch.setattr(daemon_module, "run_first_run", lambda *a: False)
    result = _daemon(home)
    assert result.exit_code == 0
    assert calls == []


def test_configured_daemon_never_enters_first_run(home, calls, monkeypatch):
    monkeypatch.setattr(daemon_module, "needs_first_run", lambda *a: False)
    monkeypatch.setattr(
        daemon_module, "run_first_run", lambda *a: pytest.fail("no debía entrar al primer arranque")
    )
    assert _daemon(home).exit_code == 0
    assert calls == ["bootstrap", "daemon"]


def test_a_fresh_home_needs_first_run(home, calls, monkeypatch):
    """Sin mocks de detección: un home recién creado no tiene agentes."""
    monkeypatch.setattr(
        daemon_module, "run_first_run", lambda *a: calls.append("first_run") or False
    )
    assert _daemon(home).exit_code == 0
    assert calls == ["first_run"]
