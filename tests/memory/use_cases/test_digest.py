"""Tests unitarios para DigestWriter — renderer único del digest markdown."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.kernel.domain.memory import MemoryEntry
from inaki.memory.use_cases.digest import DigestWriter
from inaki.shared.identity import IdentityScope


def _make_entry(content: str, tags: list[str], created_at: datetime) -> MemoryEntry:
    return MemoryEntry(
        content=content,
        embedding=[0.1] * 384,
        relevance=0.9,
        tags=tags,
        created_at=created_at,
    )


def test_render_includes_new_header_and_one_line_per_memory(mock_memory):
    cfg = MemorySettings(digest_size=3)
    writer = DigestWriter(mock_memory, agent_id="test", settings=cfg)

    entries = [
        _make_entry(
            "Le gusta Python", ["tech", "python"], datetime(2026, 4, 9, tzinfo=timezone.utc)
        ),
        _make_entry("Usa LazyVim", [], datetime(2026, 4, 8, tzinfo=timezone.utc)),
    ]

    markdown = writer.render(entries)

    assert markdown.startswith("# Recuerdos sobre el usuario")
    assert "<!-- Generado por inaki —" in markdown
    lines = markdown.splitlines()
    # Orden preservado tal como llega — el writer no reordena.
    assert lines[3] == "- [2026-04-09] Le gusta Python (tech, python)"
    assert lines[4] == "- [2026-04-08] Usa LazyVim"


def test_render_without_memories_produces_only_header(mock_memory):
    cfg = MemorySettings(digest_size=3)
    writer = DigestWriter(mock_memory, agent_id="test", settings=cfg)

    markdown = writer.render([])

    assert markdown.startswith("# Recuerdos sobre el usuario")
    assert markdown.endswith("\n")
    # Solo cabecera + línea en blanco, ninguna entrada.
    assert "- [" not in markdown


async def test_write_creates_dirs_and_writes_correct_scope(mock_memory, tmp_path):
    agent_dir = tmp_path / "agents" / "main" / "test"
    cfg = MemorySettings(digest_size=5, agent_dir=str(agent_dir))
    entry = _make_entry("Le gusta Python", ["tech"], datetime(2026, 4, 9, tzinfo=timezone.utc))
    mock_memory.get_recent.return_value = [entry]
    writer = DigestWriter(mock_memory, agent_id="test", settings=cfg)

    assert not agent_dir.exists()

    await writer.write("telegram", "-1001")

    expected_path = agent_dir / "groups" / "telegram" / "-1001" / "digest.md"
    assert expected_path == cfg.digest_file(IdentityScope("telegram", "-1001"))
    assert expected_path.exists()
    content = expected_path.read_text(encoding="utf-8")
    assert "Le gusta Python" in content


async def test_write_of_a_linked_user_goes_to_people_folder(mock_memory, tmp_path):
    cfg = MemorySettings(digest_size=5, agent_dir=str(tmp_path))
    mock_memory.get_recent.return_value = []
    writer = DigestWriter(mock_memory, agent_id="test", settings=cfg)

    await writer.write("user", "alberto")

    assert (tmp_path / "people" / "alberto" / "digest.md").exists()


async def test_write_respects_digest_size_and_filters_by_agent_and_scope(mock_memory, tmp_path):
    cfg = MemorySettings(digest_size=7, agent_dir=str(tmp_path))
    mock_memory.get_recent.return_value = []
    writer = DigestWriter(mock_memory, agent_id="agente-x", settings=cfg)

    await writer.write("cli", "local")

    mock_memory.get_recent.assert_called_once_with(
        7,
        agent_id="agente-x",
        channel="cli",
        chat_id="local",
    )


@pytest.mark.parametrize(
    ("agent_dir", "channel", "chat_id"),
    [
        ("", "telegram", "-1001"),
        ("TMP", "cli", None),
        ("TMP", None, None),
        ("TMP", "telegram", ".."),
    ],
)
async def test_write_without_entity_folder_skips_everything(
    mock_memory, tmp_path, agent_dir, channel, chat_id
):
    """Sin carpeta de entidad (sub-agente, scope sin canal/chat) no se consulta ni se escribe."""
    base = str(tmp_path) if agent_dir == "TMP" else agent_dir
    cfg = MemorySettings(digest_size=3, agent_dir=base)
    writer = DigestWriter(mock_memory, agent_id="test", settings=cfg)

    await writer.write(channel, chat_id)

    mock_memory.get_recent.assert_not_called()
    assert list(tmp_path.iterdir()) == []


async def test_write_does_not_propagate_if_get_recent_raises(mock_memory, tmp_path):
    cfg = MemorySettings(digest_size=3, agent_dir=str(tmp_path))
    mock_memory.get_recent.side_effect = RuntimeError("DB caída")
    writer = DigestWriter(mock_memory, agent_id="test", settings=cfg)

    # No debe lanzar — best-effort.
    await writer.write("telegram", "-1001")

    assert not cfg.digest_file(IdentityScope("telegram", "-1001")).exists()


async def test_write_does_not_propagate_if_path_not_writable(mock_memory, tmp_path, monkeypatch):
    cfg = MemorySettings(digest_size=3, agent_dir=str(tmp_path))
    mock_memory.get_recent.return_value = []
    writer = DigestWriter(mock_memory, agent_id="test", settings=cfg)

    def _raise_write_text(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", _raise_write_text)

    # No debe lanzar — best-effort.
    await writer.write("telegram", "-1001")
