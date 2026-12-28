"""``inaki memory`` — the operator's view of the memories, over a scratch home."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner, Result

from inaki.cli import app
from inaki.config.home import set_inaki_home
from inaki.kernel.domain.memory import MemoryEntry
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.shared.errors import EmbeddingError

CREATE = "inaki.embedding.wiring.EmbeddingProviderFactory.create"


def _vector(*head: float) -> list[float]:
    return [*head, *([0.0] * (384 - len(head)))]


COFFEE = _vector(1.0, 0.0)
TRAVEL = _vector(0.0, 1.0)


class _Embedder:
    """Maps any query to the coffee axis."""

    async def embed_query(self, text: str) -> list[float]:
        return COFFEE

    async def embed_passage(self, text: str) -> list[float]:
        return COFFEE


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
        f"workspace:\n  path: {h / 'ws'}\nuser:\n  timezone: Asia/Tokyo\n"
    )
    _write_agent(h, "bot")
    _write_agent(h, "dev")
    _write_agent(h, "solo", "memories:\n  db_filename: solo.db\n")
    monkeypatch.setenv("INAKI_HOME", str(h))
    monkeypatch.delenv("INAKI_REMOTE", raising=False)
    yield h
    set_inaki_home(None)


def _store(home: Path, file: str, *entries: MemoryEntry) -> None:
    async def _write() -> None:
        repo = SQLiteMemoryRepository(str(home / "data" / file))
        for entry in entries:
            await repo.store(entry)

    asyncio.run(_write())


def _entry(
    key: str, content: str, day: int, vector: list[float], agent: str, user: str = "marta"
) -> MemoryEntry:
    return MemoryEntry(
        id=key,
        content=content,
        embedding=vector,
        relevance=0.8,
        tags=["t"],
        created_at=datetime(2026, 12, day, 20, tzinfo=timezone.utc),
        agent_id=agent,
        channel="user",
        chat_id=user,
    )


@pytest.fixture
def seeded(home: Path) -> Path:
    _store(
        home,
        "inaki.db",
        _entry("m1", "Marta likes coffee", 1, COFFEE, "bot"),
        _entry("m2", "Marta travels to Rome", 4, TRAVEL, "bot"),
        _entry("m3", "Luis likes coffee", 3, COFFEE, "dev", user="luis"),
        MemoryEntry(
            id="m4",
            content="Group rule",
            embedding=TRAVEL,
            relevance=0.5,
            created_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
            agent_id="bot",
            channel="telegram",
            chat_id="marta",
        ),
    )
    _store(home, "solo.db", _entry("s1", "Marta drinks tea", 2, _vector(0.8, 0.6), "solo"))
    return home


def _run(*args: str, input: str | None = None) -> Result:
    return CliRunner().invoke(app, ["memory", *args], input=input)


def _ids(result: Result) -> list[str]:
    assert result.exit_code == 0, result.output
    return [m["id"] for m in json.loads(result.stdout)]


def test_list_merges_agents_and_files_newest_first(seeded: Path) -> None:
    with patch(CREATE, side_effect=AssertionError("listing needs no embedder")):
        assert _ids(_run("list", "--json")) == ["m2", "m3", "s1", "m1", "m4"]


def test_list_by_user_is_the_person_not_a_chat_with_that_id(seeded: Path) -> None:
    assert _ids(_run("list", "--user", "marta", "--json")) == ["m2", "s1", "m1"]


def test_list_limit_says_there_is_more(seeded: Path) -> None:
    result = _run("list", "--limit", "2", "--json")

    assert _ids(result) == ["m2", "m3"]
    assert "--limit" in result.stderr
    assert "--limit" not in _run("list", "--limit", "5").stderr


def test_list_json_shape_and_text(seeded: Path) -> None:
    [item] = json.loads(_run("list", "--user", "luis", "--json").stdout)
    assert item == {
        "id": "m3",
        "agent_id": "dev",
        "channel": "user",
        "chat_id": "luis",
        "content": "Luis likes coffee",
        "tags": ["t"],
        "relevance": 0.8,
        "created_at": "2026-12-04T05:00:00+09:00",
    }
    text = _run("list", "--user", "luis").stdout
    assert "m3" in text and "2026-12-04" in text and "dev" in text and "Luis likes coffee" in text


def test_search_ranks_by_meaning_across_files(seeded: Path) -> None:
    with patch(CREATE, return_value=_Embedder()) as create:
        result = _run("search", "espresso", "--json")

    assert _ids(result)[:3] == ["m1", "m3", "s1"]
    scores = [m["score"] for m in json.loads(result.stdout)]
    assert scores == sorted(scores, reverse=True)
    assert create.call_count == 1  # three agents, one identical model


def test_search_filters_before_cutting(seeded: Path) -> None:
    """``--limit 1`` for Luis finds his memory although Marta's ones score the same or better."""
    with patch(CREATE, return_value=_Embedder()):
        assert _ids(_run("search", "x", "--user", "luis", "--limit", "1", "--json")) == ["m3"]


def test_search_without_the_model_is_one_line(seeded: Path) -> None:
    with patch(CREATE, side_effect=EmbeddingError("model not downloaded")):
        result = _run("search", "x")

    assert result.exit_code == 1
    assert "model not downloaded" in result.stderr
    assert "Traceback" not in result.output


def test_search_rejects_an_empty_text(seeded: Path) -> None:
    assert _run("search", " ").exit_code == 1


def test_show(seeded: Path) -> None:
    result = _run("show", "s1")

    assert result.exit_code == 0
    assert "Marta drinks tea" in result.stdout
    assert "solo" in result.stdout
    assert "user/marta" in result.stdout


def test_show_of_an_unknown_id_fails(seeded: Path) -> None:
    result = _run("show", "nope")

    assert result.exit_code == 1
    assert "nope" in result.stderr


def _digest(home: Path) -> Path:
    return home / "agents" / "main" / "bot" / "people" / "marta" / "digest.md"


def test_delete_removes_it_from_the_list_and_from_the_prompt(seeded: Path) -> None:
    result = _run("delete", "m1", "--yes")

    assert result.exit_code == 0, result.output
    assert "m1" not in _ids(_run("list", "--json"))
    # The digest is what the agent reads every turn: it must forget too.
    digests = [p.read_text() for p in (seeded / "agents" / "main" / "bot").rglob("*.md")]
    assert any("Marta travels to Rome" in d for d in digests)
    assert not any("Marta likes coffee" in d for d in digests)
    # Only the owner's digest is written.
    assert not (seeded / "agents" / "main" / "dev" / "people").exists()


def test_delete_asks_first(seeded: Path) -> None:
    refused = _run("delete", "m1", input="n\n")

    assert refused.exit_code == 1
    assert "Marta likes coffee" in refused.output
    assert "m1" in _ids(_run("list", "--json"))

    assert _run("delete", "m1", input="y\n").exit_code == 0
    assert "m1" not in _ids(_run("list", "--json"))


def test_delete_twice_is_a_no_op(seeded: Path) -> None:
    assert _run("delete", "m1", "--yes").exit_code == 0

    again = _run("delete", "m1", "--yes")

    assert again.exit_code == 0
    assert "ya estaba" in again.stdout
    assert "borrado" in _run("show", "m1").stdout


def test_delete_of_an_unknown_id_fails(seeded: Path) -> None:
    result = _run("delete", "nope", "--yes")

    assert result.exit_code == 1
    assert "nope" in result.stderr


def test_delete_warns_if_the_digest_could_not_be_rewritten(seeded: Path) -> None:
    (seeded / "agents" / "main" / "bot" / "people").write_text("a file where a folder goes")

    result = _run("delete", "m1", "--yes")

    assert result.exit_code == 1
    assert "m1" not in _ids(_run("list", "--json"))
    assert "digest" in result.stderr


def test_missing_databases_are_not_created(home: Path) -> None:
    with patch(CREATE, side_effect=AssertionError("nothing to search")):
        assert _run("list").exit_code == 0
        assert _run("search", "x").exit_code == 0
        assert _run("show", "x").exit_code == 1

    assert not (home / "data" / "inaki.db").exists()
    assert not (home / "data" / "solo.db").exists()


def test_rejects_remote(home: Path) -> None:
    result = CliRunner().invoke(app, ["--remote", "http://pi:6497", "memory", "list"])

    assert result.exit_code == 1
    assert "--remote" in result.stderr
