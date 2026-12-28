"""``inaki sessions`` — offline CLI over a scratch home (never the real ``~/.inaki``)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from inaki.channels.gateway.sessions import PERSISTENT_TYPE, SqliteSessions
from inaki.cli import app
from inaki.config.home import set_inaki_home
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.shared.message import Message, Role

A = "01a27d801c1c80efd3b1165c9371"
B = "01a2bb8541c180efd3b1165c9371"
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    h = tmp_path / "home"
    (h / "config").mkdir(parents=True)
    (h / "config" / "global.yaml").write_text(f"workspace:\n  path: {h / 'ws'}\n")
    folder = h / "agents" / "main" / "bot"
    folder.mkdir(parents=True)
    (folder / "SOUL.md").write_text("---\nname: bot\ndescription: t\n---\nHola.\n")
    monkeypatch.setenv("INAKI_HOME", str(h))
    monkeypatch.delenv("INAKI_REMOTE", raising=False)
    with patch("inaki.cli._common.build_daemon_client", side_effect=AssertionError("daemon")):
        yield h
    set_inaki_home(None)


@pytest.fixture
def seeded(home: Path) -> Path:
    async def _seed() -> None:
        repo = SqliteSessions(home / "data" / "gateway.db")
        await repo.create("marta", "bot", PERSISTENT_TYPE, "Clonación", NOW, A)
        await repo.create("luis", "bot", PERSISTENT_TYPE, None, NOW, B)
        history = SQLiteHistoryStore(
            HistoryStoreSettings(db_filename=str(home / "data" / "history.db"))
        )
        for role, text in ((Role.USER, "hola bot"), (Role.ASSISTANT, "hola Luis")):
            await history.append(
                "bot", Message(role=role, content=text), channel="gateway", chat_id=B
            )

    asyncio.run(_seed())
    return home


def _run(home: Path, *args: str):
    return CliRunner().invoke(app, ["--home", str(home), "sessions", *args])


def test_list_prints_every_session(seeded: Path) -> None:
    result = _run(seeded, "list")

    assert result.exit_code == 0, result.output
    assert A in result.stdout and "Clonación" in result.stdout and "marta" in result.stdout
    assert B in result.stdout and "(sin título)" in result.stdout


def test_list_json_shape_and_filters(seeded: Path) -> None:
    assert _run(seeded, "mark", "unread", A).exit_code == 0

    result = _run(seeded, "list", "--unread", "--user", "marta", "--json")

    [item] = json.loads(result.stdout)
    assert set(item) == {
        "session_id", "agent_id", "tipo", "titulo", "creada", "actualizada", "no_leidos",
        "usuario_id",
    }  # fmt: skip
    assert (item["session_id"], item["no_leidos"], item["usuario_id"]) == (A, 1, "marta")
    assert json.loads(_run(seeded, "list", "--unread", "--user", "luis", "--json").stdout) == []


def test_the_limit_notice_goes_to_stderr(seeded: Path) -> None:
    result = _run(seeded, "list", "--limit", "1", "--json")

    assert len(json.loads(result.stdout)) == 1
    assert "1 de 2" in result.stderr


def test_limit_must_be_positive(seeded: Path) -> None:
    assert _run(seeded, "list", "--limit", "0").exit_code == 2


def test_mark_json_shape(seeded: Path) -> None:
    result = _run(seeded, "mark", "unread", "01a27d80", "01a2bb854", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [
        {"session_id": A, "titulo": "Clonación", "accion": "unread", "cambiado": True},
        {"session_id": B, "titulo": None, "accion": "unread", "cambiado": True},
    ]
    [again] = json.loads(_run(seeded, "mark", "unread", A, "--json").stdout)
    assert again["cambiado"] is False
    [read] = json.loads(_run(seeded, "mark", "read", A, "--json").stdout)
    assert (read["accion"], read["cambiado"]) == ("read", True)


def test_mark_text_says_what_changed(seeded: Path) -> None:
    assert "no leída" in _run(seeded, "mark", "unread", A).stdout
    assert "ya estaba" in _run(seeded, "mark", "unread", A).stdout


def test_mark_ambiguous_prefix_lists_candidates_and_changes_nothing(seeded: Path) -> None:
    result = _run(seeded, "mark", "unread", A, "01a2")

    assert result.exit_code == 1
    assert A in result.stderr and B in result.stderr
    assert json.loads(_run(seeded, "list", "--unread", "--json").stdout) == []


def test_mark_rejects_another_state(seeded: Path) -> None:
    assert _run(seeded, "mark", "leida", A).exit_code == 2


def test_find_json_by_title_and_by_message(seeded: Path) -> None:
    [by_title] = json.loads(_run(seeded, "find", "clonacion", "--json").stdout)
    [by_message] = json.loads(_run(seeded, "find", "hola luis", "--json").stdout)

    assert (by_title["session_id"], by_title["fragmento"]) == (A, None)
    assert (by_message["session_id"], by_message["fragmento"]) == (B, "hola Luis")


def test_find_empty_text_is_an_error(seeded: Path) -> None:
    assert _run(seeded, "find", "  ").exit_code == 1


def test_find_warns_when_an_agent_history_is_missing(seeded: Path) -> None:
    history = seeded / "data" / "history.db"
    history.unlink()

    result = _run(seeded, "find", "clonacion", "--json")

    assert [i["session_id"] for i in json.loads(result.stdout)] == [A]
    assert "bot" in result.stderr
    assert not history.exists()


def test_show_text_and_json(seeded: Path) -> None:
    text = _run(seeded, "show", "01a2bb854")
    data = json.loads(_run(seeded, "show", B, "--json").stdout)

    assert text.exit_code == 0, text.output
    assert text.stdout.index("hola bot") < text.stdout.index("hola Luis")
    assert data["session_id"] == B
    assert [(m["role"], m["content"]) for m in data["mensajes"]] == [
        ("user", "hola bot"),
        ("assistant", "hola Luis"),
    ]


def test_show_missing_history_is_null_with_a_warning(seeded: Path) -> None:
    (seeded / "data" / "history.db").unlink()

    result = _run(seeded, "show", B, "--json")

    assert json.loads(result.stdout)["mensajes"] is None
    assert "bot" in result.stderr


def test_without_gateway_db_nothing_is_created(home: Path) -> None:
    db = home / "data" / "gateway.db"

    assert json.loads(_run(home, "list", "--json").stdout) == []
    assert json.loads(_run(home, "find", "x", "--json").stdout) == []
    assert _run(home, "show", A).exit_code == 1
    assert _run(home, "mark", "read", A).exit_code == 1
    assert not db.exists()


def test_a_database_error_is_one_line(seeded: Path) -> None:
    with patch.object(
        SqliteSessions, "list_all", side_effect=sqlite3.OperationalError("database is locked")
    ):
        result = _run(seeded, "list")

    assert result.exit_code == 1
    assert "database is locked" in result.stderr
    assert isinstance(result.exception, SystemExit)


def test_remote_is_rejected(seeded: Path) -> None:
    result = CliRunner().invoke(
        app,
        ["--home", str(seeded), "--remote", "http://pi:6497", "sessions", "mark", "unread", A],
    )

    assert result.exit_code == 1
    assert "--remote" in result.stderr
    assert json.loads(_run(seeded, "list", "--unread", "--json").stdout) == []
