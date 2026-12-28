"""``inaki history`` — read-only access to the stored conversations, over a scratch home."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from inaki.cli import app
from inaki.config.home import set_inaki_home
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.shared.message import Message, MessageOrigin, Role

START = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
GROUP = "-1001582404077"


def _write_agent(home: Path, name: str, config: str = "") -> None:
    folder = home / "agents" / "main" / name
    folder.mkdir(parents=True)
    (folder / "SOUL.md").write_text(f"---\nname: {name}\ndescription: t\n---\nHola.\n")
    if config:
        (folder / "config.yaml").write_text(config)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    h = tmp_path / "home"
    (h / "config").mkdir(parents=True)
    (h / "config" / "global.yaml").write_text(
        f"workspace:\n  path: {h / 'ws'}\n"
        "user:\n  timezone: Asia/Tokyo\nchat_history:\n  db_filename: context.db\n"
    )
    _write_agent(h, "bot")
    _write_agent(h, "dev", "chat_history:\n  db_filename: dev.db\n")
    monkeypatch.setenv("INAKI_HOME", str(h))
    monkeypatch.delenv("INAKI_REMOTE", raising=False)
    yield h
    set_inaki_home(None)


def _seed(home: Path, file: str, agent: str, rows: list[tuple[str, str, int, Message]]) -> None:
    """``rows`` = (channel, chat_id, minutes after START, message)."""

    async def _write() -> None:
        store = SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(home / "data" / file)))
        for channel, chat_id, minutes, message in rows:
            message.timestamp = START + timedelta(minutes=minutes)
            await store.append(agent, message, channel=channel, chat_id=chat_id)

    asyncio.run(_write())


def _user(text: str, origin: MessageOrigin | None = None) -> Message:
    return Message(role=Role.USER, content=text, origin=origin)


def _bot(text: str) -> Message:
    return Message(role=Role.ASSISTANT, content=text)


@pytest.fixture
def seeded(home: Path) -> Path:
    _seed(
        home,
        "context.db",
        "bot",
        [
            ("telegram", "7", 0, _user("Reservé el avión a Córdoba")),
            ("telegram", "7", 1, _bot("Anotado: avión a Córdoba")),
            ("telegram", GROUP, 4, _user("hola grupo")),
            (
                "telegram",
                "7",
                5,
                Message(
                    role=Role.ASSISTANT,
                    content="",
                    tool_calls=[{"id": "c", "function": {"name": "avion", "arguments": "{}"}}],
                ),
            ),
            (
                "telegram",
                "7",
                6,
                Message(role=Role.TOOL, content="avion tool output", tool_call_id="c"),
            ),
            ("telegram", "7", 7, _user("revisa los vuelos", MessageOrigin.SCHEDULER)),
        ],
    )
    # Written later but in another file: ids restart, so only the date can order them.
    _seed(home, "dev.db", "dev", [("telegram", "7", 3, _user("el AVION sale tarde"))])
    return home


def _run(*args: str) -> Result:
    return CliRunner().invoke(app, ["history", *args])


def _texts(result: Result, *, field: str = "content") -> list[str]:
    assert result.exit_code == 0, result.output
    return [m[field] for m in json.loads(result.stdout)]


def test_search_ignores_case_and_accents_across_files(seeded: Path) -> None:
    # Newest first, without the tool trace.
    assert _texts(_run("search", "avion", "--json")) == [
        "el AVION sale tarde",
        "Anotado: avión a Córdoba",
        "Reservé el avión a Córdoba",
    ]


def test_search_filters(seeded: Path) -> None:
    assert len(_texts(_run("search", "avion", "--role", "assistant", "--json"))) == 1
    assert len(_texts(_run("search", "avion", "--agent", "dev", "--json"))) == 1
    assert len(_texts(_run("search", "avion", "--channel", "gateway", "--json"))) == 0
    assert _texts(_run("search", "hola", "--chat-id", GROUP, "--json")) == ["hola grupo"]
    assert _texts(_run("search", "hola", "--chat-id", "7", "--json")) == []


def test_search_rejects_other_roles(seeded: Path) -> None:
    assert _run("search", "avion", "--role", "tool").exit_code == 2


def test_search_json_shape(seeded: Path) -> None:
    [item] = json.loads(_run("search", "vuelos", "--json").stdout)

    assert item == {
        "id": 6,
        "agent_id": "bot",
        "channel": "telegram",
        "chat_id": "7",
        "role": "user",
        "origin": "scheduler",
        "timestamp": "2026-12-01T19:07:00+09:00",
        "content": "revisa los vuelos",
        "fragmento": "revisa los vuelos",
    }


def test_search_limit_says_there_is_more(seeded: Path) -> None:
    result = _run("search", "avion", "--limit", "2", "--json")

    assert len(json.loads(result.stdout)) == 2
    assert "--limit" in result.stderr
    assert "--limit" not in _run("search", "avion", "--limit", "3").stderr


def test_search_text_output(seeded: Path) -> None:
    result = _run("search", "vuelos")

    assert "2026-12-01 19:07" in result.stdout
    assert "telegram/7" in result.stdout
    assert "scheduler" in result.stdout  # the person did not write it


def test_no_match_warns_that_history_is_pruned(seeded: Path) -> None:
    result = _run("search", "zanahoria")

    assert result.exit_code == 0
    assert "Sin coincidencias" in result.stdout
    assert "consolidación" in result.stderr


def test_an_empty_search_text_is_an_error(seeded: Path) -> None:
    assert _run("search", "  ").exit_code == 1


def test_last_is_chronological_across_files(seeded: Path) -> None:
    out = _run("last", "--limit", "3").stdout

    positions = [out.index(t) for t in ("el AVION sale tarde", "hola grupo", "revisa los vuelos")]
    assert positions == sorted(positions)
    assert "Anotado" not in out
    assert "tool output" not in out


def test_last_of_one_chat(seeded: Path) -> None:
    out = _run("last", "--chat-id", GROUP).stdout

    assert "hola grupo" in out
    assert "vuelos" not in out


def test_export_markdown(seeded: Path) -> None:
    result = _run("export", "7", "--agent", "bot")

    assert result.exit_code == 0, result.output
    out = result.stdout
    assert out.startswith("# telegram/7")
    assert out.index("Reservé") < out.index("Anotado") < out.index("revisa los vuelos")
    assert "sale tarde" not in out


def test_export_accepts_a_negative_chat_id(seeded: Path) -> None:
    result = _run("export", GROUP, "--format", "json")

    assert _texts(result) == ["hola grupo"]


def test_export_of_an_ambiguous_chat_lists_the_candidates(seeded: Path) -> None:
    result = _run("export", "7")

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "--agent bot --channel telegram" in result.stderr
    assert "--agent dev --channel telegram" in result.stderr


def test_export_of_an_unknown_chat_fails(seeded: Path) -> None:
    result = _run("export", "404")

    assert result.exit_code == 1
    assert "404" in result.stderr


def test_dates_are_in_the_users_timezone_and_until_includes_the_day(home: Path) -> None:
    # START is 19:00 in Tokyo: +4h59 is still that day there, +5h is the next one.
    _seed(
        home,
        "context.db",
        "bot",
        [
            ("cli", "a", 0, _user("same day")),
            ("cli", "a", 299, _user("last minute")),
            ("cli", "a", 300, _user("next day")),
        ],
    )

    def _export(*args: str) -> list[str]:
        return _texts(_run("export", "a", "--format", "json", *args))

    assert _export("--hasta", "2026-12-01") == ["same day", "last minute"]
    assert _export("--desde", "2026-12-02") == ["next day"]
    assert _export("--desde", "2026-12-01T20:00", "--hasta", "2026-12-01T23:59") == ["last minute"]
    assert _export("--desde", "2026-12-01T15:00Z") == ["next day"]


def test_an_empty_range_is_not_an_unknown_chat(seeded: Path) -> None:
    result = _run("export", GROUP, "--desde", "2030-01-01", "--format", "json")

    assert result.exit_code == 0
    assert json.loads(result.stdout) == []


def test_a_bad_date_is_an_error(seeded: Path) -> None:
    result = _run("export", GROUP, "--desde", "ayer")

    assert result.exit_code == 1
    assert "ayer" in result.stderr


def test_reading_never_writes(home: Path) -> None:
    """An old database is read as it is: no columns added, no byte changed."""
    path = home / "data" / "context.db"
    path.parent.mkdir()
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE history (id INTEGER PRIMARY KEY, agent_id TEXT, role TEXT, content TEXT,"
            " created_at TEXT, infused INTEGER, channel TEXT, chat_id TEXT, tool_calls TEXT,"
            " tool_call_id TEXT, full_ref TEXT, full_content TEXT, origin TEXT)"
        )
        conn.execute(
            "INSERT INTO history (agent_id, role, content, created_at, channel, chat_id)"
            " VALUES ('bot', 'user', 'old row', '2026-01-01T00:00:00+00:00', 'cli', 'x')"
        )
    conn.close()
    path.chmod(0o400)
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    assert _texts(_run("search", "old", "--json")) == ["old row"]
    assert "old row" in _run("last").stdout
    assert "old row" in _run("export", "x").stdout

    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_missing_databases_are_not_created(home: Path) -> None:
    for args in (("search", "x"), ("last",)):
        assert _run(*args).exit_code == 0

    assert _run("export", "x").exit_code == 1
    assert not (home / "data" / "context.db").exists()
    assert not (home / "data" / "dev.db").exists()


def test_an_unreadable_database_is_one_line(home: Path) -> None:
    (home / "data").mkdir()
    (home / "data" / "dev.db").write_text("this is not a database, not even close")

    result = _run("last")

    assert result.exit_code == 1
    assert "dev.db" in result.stderr
    assert "Traceback" not in result.output


def test_rejects_remote(home: Path) -> None:
    result = CliRunner().invoke(app, ["--remote", "http://pi:6497", "history", "last"])

    assert result.exit_code == 1
    assert "--remote" in result.stderr
