"""``memories.digest_filename`` se retiró (``user-data-layout``): el digest vive en la
carpeta de entidad del agente. Como una clave desconocida aborta el arranque, la
migración la quita de ``global.yaml`` y de la capa de cada agente."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from inaki.config.loader import migrate_digest_filename_removed


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path


def test_removes_the_key_from_global_and_every_agent_layer(
    home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config_dir = home / "config"
    agents_dir = home / "agents"
    global_yaml = _write(
        config_dir / "global.yaml",
        "memories:\n  # mi comentario\n  digest_filename: mem/d_{agent_id}.md\n  digest_size: 9\n",
    )
    main_layer = _write(
        agents_dir / "main" / "inaki" / "config.yaml",
        "memories:\n  digest_filename: x.md\nname_extra: 1\n",
    )
    sub_layer = _write(
        agents_dir / "sub" / "helper" / "config.yaml", "memories:\n  digest_filename: y.md\n"
    )
    _write(agents_dir / "main" / "inaki" / "SOUL.md", "hola")

    with caplog.at_level(logging.WARNING, logger="inaki.config.loader"):
        migrate_digest_filename_removed(config_dir, agents_dir)

    assert global_yaml.read_text(encoding="utf-8") == (
        "memories:\n  # mi comentario\n  digest_size: 9\n"
    )
    assert "digest_filename" not in main_layer.read_text(encoding="utf-8")
    assert "name_extra: 1" in main_layer.read_text(encoding="utf-8")
    assert "digest_filename" not in sub_layer.read_text(encoding="utf-8")
    warnings = [r for r in caplog.records if "digest_filename" in r.getMessage()]
    assert len(warnings) == 3
    assert all("people/" in r.getMessage() for r in warnings)


def test_is_idempotent_and_leaves_layers_without_the_key_untouched(home: Path) -> None:
    config_dir = home / "config"
    agents_dir = home / "agents"
    global_yaml = _write(config_dir / "global.yaml", "memories:\n  digest_size: 9\n")
    layer = _write(agents_dir / "main" / "inaki" / "config.yaml", "llm:\n  model: x\n")
    before = (global_yaml.read_text(encoding="utf-8"), layer.read_text(encoding="utf-8"))

    migrate_digest_filename_removed(config_dir, agents_dir)
    migrate_digest_filename_removed(config_dir, agents_dir)

    assert (global_yaml.read_text(encoding="utf-8"), layer.read_text(encoding="utf-8")) == before


def test_without_config_files_does_nothing(home: Path) -> None:
    migrate_digest_filename_removed(home / "config", home / "agents")
