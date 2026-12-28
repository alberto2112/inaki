"""``inaki sessions instructions`` — gateway sessions and any other channel's chats, offline."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from inaki.channels.gateway.sessions import SqliteSessions
from inaki.cli import app
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role
from tests.cli.test_sessions_cli import A, B, home, seeded  # noqa: F401

CHAT = "telegram:-100123"


def _run(home: Path, *args: str, stdin: str | None = None):  # noqa: F811
    argv = ["--home", str(home), "sessions", "instructions", *args]
    return CliRunner().invoke(app, argv, input=stdin)


def _store(home: Path) -> SQLiteHistoryStore:  # noqa: F811
    return SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(home / "data" / "history.db")))


def _stored(home: Path, channel: str, chat_id: str, agent: str = "bot") -> str:  # noqa: F811
    return asyncio.run(_store(home).load_instructions(agent, IdentityScope(channel, chat_id)))


def _say(home: Path, agent: str) -> None:  # noqa: F811
    message = Message(role=Role.USER, content="hola")
    asyncio.run(_store(home).append(agent, message, channel="telegram", chat_id="-100123"))


def _add_agent(home: Path, name: str) -> None:  # noqa: F811
    folder = home / "agents" / "main" / name
    folder.mkdir(parents=True)
    (folder / "SOUL.md").write_text(f"---\nname: {name}\ndescription: t\n---\nHola.\n")


def test_session_set_show_and_clear_by_prefix(seeded: Path) -> None:  # noqa: F811
    assert "(sin instrucciones)" in _run(seeded, "01a2bb854").stdout

    result = _run(seeded, "01a2bb854", "--set", "  Sé breve. ")
    assert result.exit_code == 0, result.output
    assert _stored(seeded, "gateway", B) == "Sé breve."
    assert _stored(seeded, "gateway", A) == ""
    assert _run(seeded, f"gateway:{B}").stdout == "Sé breve.\n"

    assert _run(seeded, B, "--clear").exit_code == 0
    assert _stored(seeded, "gateway", B) == ""


def test_session_errors_change_nothing(seeded: Path) -> None:  # noqa: F811
    ambiguous = _run(seeded, "01a2", "--set", "x")
    assert ambiguous.exit_code == 1
    assert A in ambiguous.stderr and B in ambiguous.stderr
    assert _run(seeded, "ffff", "--set", "x").exit_code == 1
    assert _run(seeded, B, "--agent", "bot", "--set", "x").exit_code == 1
    assert _stored(seeded, "gateway", A) == _stored(seeded, "gateway", B) == ""


def test_text_kept_by_the_previous_version_is_shown(seeded: Path) -> None:  # noqa: F811
    async def _legacy() -> None:
        async with SqliteSessions(seeded / "data" / "gateway.db")._connect() as db:
            await db.execute("INSERT INTO instrucciones_sesion VALUES (?, 'luis', 'Vieja.')", (B,))
            await db.commit()

    asyncio.run(_legacy())
    assert _run(seeded, B).stdout == "Vieja.\n"


def test_telegram_chat_finds_its_only_agent(seeded: Path) -> None:  # noqa: F811
    _say(seeded, "bot")

    result = _run(seeded, CHAT, "--set", "En inglés.", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "agent_id": "bot",
        "channel": "telegram",
        "chat_id": "-100123",
        "instrucciones": "En inglés.",
    }
    assert _stored(seeded, "telegram", "-100123") == "En inglés."


def test_telegram_chat_with_two_agents_needs_agent(seeded: Path) -> None:  # noqa: F811
    _add_agent(seeded, "ana")
    _say(seeded, "bot")
    _say(seeded, "ana")

    result = _run(seeded, CHAT, "--set", "x")
    assert result.exit_code == 1
    assert "ana, bot" in result.stderr

    assert _run(seeded, CHAT, "--agent", "ana", "--set", "x").exit_code == 0
    assert _stored(seeded, "telegram", "-100123", "ana") == "x"
    assert _stored(seeded, "telegram", "-100123", "bot") == ""


def test_chat_without_messages_needs_agent_and_warns(home: Path) -> None:  # noqa: F811
    assert _run(home, CHAT).exit_code == 1

    shown = _run(home, CHAT, "--agent", "bot")
    assert "(sin instrucciones)" in shown.stdout
    assert not (home / "data" / "history.db").exists()

    result = _run(home, CHAT, "--agent", "bot", "--set", "Sé breve.")
    assert result.exit_code == 0, result.output
    assert "no tiene mensajes" in result.stderr
    assert _stored(home, "telegram", "-100123") == "Sé breve."


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (("telegrm:1", "--agent", "bot", "--set", "x"), "telegrm"),
        (("cli:1", "--agent", "bot", "--set", "x"), "cli"),
        (("telegram:", "--agent", "bot", "--set", "x"), "CHAT_ID"),
        (("telegram:1", "--agent", "nadie", "--set", "x"), "nadie"),
        ((CHAT, "--agent", "bot", "--set", "x", "--clear"), "excluyen"),
        ((CHAT, "--agent", "bot", "--set", "  "), "--clear"),
        ((CHAT, "--agent", "bot", "--set", "x" * 4001), "4000"),
    ],
)
def test_invalid_calls_are_one_line_errors(
    seeded: Path,  # noqa: F811
    args: tuple[str, ...],
    error: str,
) -> None:
    result = _run(seeded, *args)

    assert result.exit_code == 1
    assert error in result.stderr
    assert "Traceback" not in result.output


def test_file_and_stdin(seeded: Path, tmp_path: Path) -> None:  # noqa: F811
    path = tmp_path / "notes.md"
    path.write_text("Línea 1\nLínea 2\n", encoding="utf-8")

    assert _run(seeded, B, "--file", str(path)).exit_code == 0
    assert _stored(seeded, "gateway", B) == "Línea 1\nLínea 2"

    assert _run(seeded, B, "--file", "-", stdin="Desde stdin").exit_code == 0
    assert _stored(seeded, "gateway", B) == "Desde stdin"
