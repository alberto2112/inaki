"""``inaki status`` — a glance at the instance, over a scratch home."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from typer.testing import CliRunner, Result

from inaki.channels.gateway.sessions import PERSISTENT_TYPE, SqliteSessions
from inaki.cli import app
from inaki.config.home import set_inaki_home
from inaki.scheduler.adapters.sqlite_repo import SQLiteSchedulerRepo
from inaki.scheduler.domain.task import (
    AgentSendPayload,
    ScheduledTask,
    TaskKind,
    TriggerType,
)

SESSION = "01a27d801c1c80efd3b1165c9371"
SHOW = (
    "LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=2\n"
    "ExecMainStatus=0\nMemoryCurrent=314572800\n"
    "ActiveEnterTimestamp=Mon 2026-12-28 08:00:00 CET\n"
)


def _write_agent(home: Path, name: str, config: str) -> None:
    folder = home / "agents" / "main" / name
    folder.mkdir(parents=True)
    (folder / "SOUL.md").write_text(f"---\nname: {name}\ndescription: t\n---\nHola.\n")
    (folder / "config.yaml").write_text(config)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    h = tmp_path / "home"
    (h / "config").mkdir(parents=True)
    (h / "config" / "global.yaml").write_text(
        f"workspace:\n  path: {h / 'ws'}\nadmin:\n  port: 7001\nuser:\n  timezone: Asia/Tokyo\n"
    )
    _write_agent(
        h,
        "general",
        "channels:\n  gateway:\n    enabled: true\n"
        "  telegram:\n    enabled: true\n    token: '1:very-secret'\n",
    )
    _write_agent(h, "dev", "channels:\n  gateway:\n    enabled: true\n")
    monkeypatch.setenv("INAKI_HOME", str(h))
    monkeypatch.delenv("INAKI_REMOTE", raising=False)
    yield h
    set_inaki_home(None)


@pytest.fixture
def daemon() -> Iterator[list[str]]:
    """A daemon that answers ``/health``; yields the URLs asked."""
    asked: list[str] = []

    def _get(url: str, **_: object) -> httpx.Response:
        asked.append(url)
        code = 200 if url.endswith("/health") else 404
        return httpx.Response(code, json={}, request=httpx.Request("GET", url))

    with patch("inaki.cli.client.httpx.get", side_effect=_get):
        yield asked


@pytest.fixture
def no_daemon() -> Iterator[None]:
    with patch("inaki.cli.client.httpx.get", side_effect=httpx.ConnectError("refused")):
        yield


@pytest.fixture(autouse=True)
def systemctl() -> Iterator[None]:
    done = subprocess.CompletedProcess([], 0, stdout=SHOW, stderr="")
    with patch("inaki.cli.status.subprocess.run", return_value=done):
        yield


def _status(*args: str) -> Result:
    return CliRunner().invoke(app, ["status", *args])


def _task(name: str, when: datetime, *, enabled: bool = True) -> ScheduledTask:
    return ScheduledTask(
        name=name,
        task_kind=TaskKind.ONESHOT,
        trigger_type=TriggerType.AGENT_SEND,
        trigger_payload=AgentSendPayload(agent_id="dev", task="x"),
        schedule=when.isoformat(),
        enabled=enabled,
        created_by="dev",
        next_run=when,
    )


def test_everything_up(home: Path, daemon: list[str]) -> None:
    result = _status()

    assert result.exit_code == 0, result.output
    assert daemon[0] == "http://127.0.0.1:7001/health"
    assert "7001" in result.stdout
    assert "active (running)" in result.stdout
    assert "300 MB" in result.stdout
    assert "very-secret" not in result.output


def test_channels_are_one_generic_list(home: Path, daemon: list[str]) -> None:
    data = json.loads(_status("--json").stdout)

    assert [(c["canal"], c["agentes"]) for c in data["canales"]] == [
        ("gateway", ["dev", "general"]),
        ("telegram", ["general"]),
    ]


def test_daemon_down_exits_1_and_still_reports(home: Path, no_daemon: None) -> None:
    result = _status("--json")

    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["daemon"]["responde"] is False
    assert data["daemon"]["puerto"] == 7001
    assert len(data["canales"]) == 2
    assert data["disco"]["total"] > 0


def test_a_broken_response_counts_as_down(home: Path) -> None:
    with patch("inaki.cli.client.httpx.get", side_effect=httpx.ReadError("cut")):
        result = _status()

    assert result.exit_code == 1
    assert "no responde" in result.stdout


def test_unread_sessions_belong_to_the_gateway(home: Path, daemon: list[str]) -> None:
    async def _seed() -> None:
        repo = SqliteSessions(home / "data" / "gateway.db")
        await repo.create("marta", "dev", PERSISTENT_TYPE, "t", datetime.now(timezone.utc), SESSION)

    asyncio.run(_seed())
    marked = CliRunner().invoke(app, ["sessions", "mark", "unread", SESSION])
    assert marked.exit_code == 0, marked.output

    data = json.loads(_status("--json").stdout)

    by_name = {c["canal"]: c for c in data["canales"]}
    assert by_name["gateway"]["sesiones_no_leidas"] == 1
    assert "sesiones_no_leidas" not in by_name["telegram"]
    assert "1 sesión no leída" in _status().stdout


def test_next_three_enabled_tasks_in_order(home: Path, daemon: list[str]) -> None:
    start = datetime(2027, 1, 1, tzinfo=timezone.utc)

    async def _seed() -> None:
        repo = SQLiteSchedulerRepo(str(home / "data" / "scheduler.db"))
        for name, hours, enabled in (
            ("fourth", 4, True),
            ("off", 0, False),
            ("second", 2, True),
            ("first", 1, True),
            ("third", 3, True),
        ):
            await repo.save_task(_task(name, start + timedelta(hours=hours), enabled=enabled))

    asyncio.run(_seed())

    data = json.loads(_status("--json").stdout)
    assert [t["nombre"] for t in data["tareas"]] == ["first", "second", "third"]
    # The user's zone (Tokyo, +9), not the machine's.
    assert "2027-01-01 10:00" in _status().stdout


def test_consulting_creates_nothing(home: Path, daemon: list[str]) -> None:
    before = sorted(home.rglob("*"))

    assert _status().exit_code == 0

    assert sorted(home.rglob("*")) == before


def test_a_missing_home_is_not_created(tmp_path: Path, no_daemon: None) -> None:
    missing = tmp_path / "nope"
    try:
        result = CliRunner().invoke(app, ["--home", str(missing), "status"])
    finally:
        set_inaki_home(None)

    assert result.exit_code == 1
    assert not missing.exists()
    assert "Disco" in result.stdout


def test_broken_global_config_does_not_hide_the_rest(home: Path, daemon: list[str]) -> None:
    (home / "config" / "global.yaml").write_text("nonsense_key: 1\n")

    result = _status("--json")

    assert result.exit_code == 1  # without the config the daemon cannot be checked
    data = json.loads(result.stdout)
    assert any("nonsense_key" in e for e in data["errores"])
    assert data["servicio"]["estado"] == "active"
    assert data["disco"]["total"] > 0
    assert data["canales"] is None


def test_a_broken_agent_still_lets_the_daemon_be_checked(home: Path, daemon: list[str]) -> None:
    (home / "agents" / "main" / "dev" / "config.yaml").write_text("nonsense_key: 1\n")

    result = _status("--json")

    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["daemon"]["responde"] is True
    assert any("nonsense_key" in e for e in data["errores"])


def test_an_unreadable_database_only_loses_its_section(home: Path, daemon: list[str]) -> None:
    (home / "data").mkdir()
    (home / "data" / "scheduler.db").write_text("this is not a database, not even close")

    result = _status("--json")

    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["tareas"] is None
    assert len(data["canales"]) == 2
    assert data["errores"]


def test_without_systemd(home: Path, daemon: list[str]) -> None:
    with patch("inaki.cli.status.subprocess.run", side_effect=FileNotFoundError):
        result = _status()

    assert result.exit_code == 0
    assert "no disponible" in result.stdout


def test_a_unit_that_is_not_installed(home: Path, daemon: list[str]) -> None:
    done = subprocess.CompletedProcess(
        [], 0, stdout="LoadState=not-found\nActiveState=inactive\nSubState=dead\n", stderr=""
    )
    with patch("inaki.cli.status.subprocess.run", return_value=done):
        assert "no está instalado" in _status().stdout


def test_rejects_remote(home: Path) -> None:
    result = CliRunner().invoke(app, ["--remote", "http://pi:6497", "status"])

    assert result.exit_code == 1
    assert "--remote" in result.stderr


def test_disk_is_the_one_of_the_home(home: Path, daemon: list[str]) -> None:
    with patch("inaki.cli.status.shutil.disk_usage", wraps=shutil.disk_usage) as usage:
        _status()

    usage.assert_called_once_with(home)
