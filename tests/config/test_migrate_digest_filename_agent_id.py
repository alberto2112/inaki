"""Migración: el default de ``memories.digest_filename`` ganó ``{agent_id}``.

El digest compartido entre agentes se pisaba (mismo scope, mismo fichero). Solo se
reescribe el LITERAL del viejo default: un template propio puede ser deliberado.
"""

from __future__ import annotations

import logging
from pathlib import Path

from inaki.config.loader import migrate_digest_filename_agent_id

VIEJO = "mem/digest_{channel}_{chat_id}.md"
NUEVO = "mem/digest_{agent_id}_{channel}_{chat_id}.md"


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    config_dir = tmp_path / "config"
    agents_dir = tmp_path / "agents"
    (agents_dir / "sub-agents").mkdir(parents=True)
    config_dir.mkdir()
    return config_dir, agents_dir


def test_reescribe_el_literal_viejo_en_global_y_agentes(tmp_path, caplog) -> None:
    config_dir, agents_dir = _dirs(tmp_path)
    (config_dir / "global.yaml").write_text(
        f"memories:\n  digest_size: 7  # el mío\n  digest_filename: {VIEJO}\n", encoding="utf-8"
    )
    (agents_dir / "a1.yaml").write_text(
        f'id: a1\nmemories:\n  digest_filename: "{VIEJO}"\n', encoding="utf-8"
    )
    (agents_dir / "sub-agents" / "s1.yaml").write_text(
        f"id: s1\nmemories:\n  digest_filename: {VIEJO}\n", encoding="utf-8"
    )

    with caplog.at_level(logging.INFO):
        migrate_digest_filename_agent_id(config_dir, agents_dir)

    g = (config_dir / "global.yaml").read_text(encoding="utf-8")
    assert NUEVO in g and VIEJO not in g
    assert "# el mío" in g, "los comentarios se preservan"
    assert NUEVO in (agents_dir / "a1.yaml").read_text(encoding="utf-8")
    assert NUEVO in (agents_dir / "sub-agents" / "s1.yaml").read_text(encoding="utf-8")
    infos = [
        r for r in caplog.records if r.levelno == logging.INFO and r.name == "inaki.config.loader"
    ]
    assert len(infos) == 3


def test_no_toca_un_template_propio(tmp_path) -> None:
    config_dir, agents_dir = _dirs(tmp_path)
    original = "memories:\n  digest_filename: mem/mio_{channel}.md   # propio\n"
    (config_dir / "global.yaml").write_text(original, encoding="utf-8")

    migrate_digest_filename_agent_id(config_dir, agents_dir)

    assert (config_dir / "global.yaml").read_text(encoding="utf-8") == original


def test_idempotente(tmp_path, caplog) -> None:
    config_dir, agents_dir = _dirs(tmp_path)
    (config_dir / "global.yaml").write_text(
        f"memories:\n  digest_filename: {VIEJO}\n", encoding="utf-8"
    )
    with caplog.at_level(logging.INFO):
        migrate_digest_filename_agent_id(config_dir, agents_dir)
    caplog.clear()
    despues = (config_dir / "global.yaml").read_text(encoding="utf-8")

    with caplog.at_level(logging.INFO):
        migrate_digest_filename_agent_id(config_dir, agents_dir)

    assert (config_dir / "global.yaml").read_text(encoding="utf-8") == despues
    assert not [r for r in caplog.records if r.name == "inaki.config.loader"]


def test_sin_ficheros_no_hace_nada(tmp_path) -> None:
    migrate_digest_filename_agent_id(tmp_path / "x", tmp_path / "y")
