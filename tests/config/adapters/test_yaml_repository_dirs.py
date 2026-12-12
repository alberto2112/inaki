"""``YamlRepository`` con el agente como carpeta (``SOUL.md`` + ``config.yaml``).

La capa de un agente sigue siendo UN dict para los use cases (id, name,
description, system_prompt y el resto); el adapter la reparte en dos ficheros.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from inaki.config import AgentRegistry
from inaki.config.adapters.yaml_repository import YamlRepository
from inaki.config.ports import LayerName

_GLOBAL_RAW: dict = {
    "llm": {"provider": "openrouter", "model": "anthropic/claude-3-5-haiku"},
    "embedding": {"provider": "e5_onnx", "model_dirname": "models/e5-small"},
    "memories": {"db_filename": "data/inaki.db"},
    "history": {"db_filename": "data/history.db"},
}

_AGENT = {
    "id": "inaki",
    "name": "Iñaki",
    "description": "el asistente de casa",
    "system_prompt": "Sos Iñaki.\n\nAyudás.",
    "llm": {"model": "otro/modelo"},
}


@pytest.fixture
def repo(tmp_path: Path) -> YamlRepository:
    return YamlRepository(tmp_path / "config", tmp_path / "agents")


def _folder(repo: YamlRepository, sub: bool = False) -> Path:
    return repo._agents_dir / ("sub" if sub else "main")


def test_writing_agent_splits_soul_and_config(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENT), agent_id="inaki")

    directory = _folder(repo) / "inaki"
    soul = (directory / "SOUL.md").read_text(encoding="utf-8")
    assert soul.startswith("---\n")
    assert "name: Iñaki" in soul
    assert "description: el asistente de casa" in soul
    assert soul.rstrip().endswith("Sos Iñaki.\n\nAyudás.")
    config = (directory / "config.yaml").read_text(encoding="utf-8")
    assert "otro/modelo" in config
    for key in ("id:", "name:", "description:", "system_prompt:"):
        assert key not in config


def test_reading_agent_reassembles_it(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENT), agent_id="inaki")

    assert dict(repo.read_layer(LayerName.AGENT, agent_id="inaki")) == _AGENT


def test_written_content_loads_with_loader(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENT), agent_id="inaki")
    repo.write_layer(
        LayerName.SUB_AGENT,
        {"id": "busca", "name": "busca", "description": "busca", "system_prompt": "x"},
        agent_id="busca",
    )

    registry = AgentRegistry(repo._agents_dir, _GLOBAL_RAW)

    cfg = registry.get("inaki")
    assert (cfg.name, cfg.system_prompt, cfg.llm.model) == (
        "Iñaki",
        "Sos Iñaki.\n\nAyudás.",
        "otro/modelo",
    )
    assert registry.is_sub_agent("busca")


def test_rewrite_preserves_config_comments(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENT), agent_id="inaki")
    config = _folder(repo) / "inaki" / "config.yaml"
    config.write_text("# mi comentario\nllm:\n  model: otro/modelo  # al lado\n", encoding="utf-8")

    layer = repo.read_layer(LayerName.AGENT, agent_id="inaki")
    layer["llm"]["model"] = "tercero/modelo"
    repo.write_layer(LayerName.AGENT, layer, agent_id="inaki")

    text = config.read_text(encoding="utf-8")
    assert "# mi comentario" in text
    assert "# al lado" in text
    assert "tercero/modelo" in text


def test_without_config_no_config_yaml_remains(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENT), agent_id="inaki")
    without_config = {k: v for k, v in _AGENT.items() if k != "llm"}

    repo.write_layer(LayerName.AGENT, without_config, agent_id="inaki")

    assert not (_folder(repo) / "inaki" / "config.yaml").exists()
    assert dict(repo.read_layer(LayerName.AGENT, agent_id="inaki")) == without_config


def test_identity_defaults_are_not_written(repo: YamlRepository) -> None:
    """``name`` igual al id y ``description`` vacía son lo que el loader ya asume."""
    repo.write_layer(
        LayerName.AGENT,
        {"id": "solo", "name": "solo", "description": "", "system_prompt": "hola"},
        agent_id="solo",
    )

    assert (_folder(repo) / "solo" / "SOUL.md").read_text(encoding="utf-8") == "hola\n"


def test_id_different_from_folder_is_not_written(repo: YamlRepository) -> None:
    with pytest.raises(ValueError, match="otro"):
        repo.write_layer(LayerName.AGENT, {**_AGENT, "id": "otro"}, agent_id="inaki")

    assert not (_folder(repo) / "inaki").exists()


def test_both_files_end_with_600_permissions(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENT), agent_id="inaki")

    for name in ("SOUL.md", "config.yaml"):
        mode = stat.S_IMODE((_folder(repo) / "inaki" / name).stat().st_mode)
        assert mode == 0o600, name


def test_list_and_exists_by_folder(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENT), agent_id="inaki")
    repo.write_layer(
        LayerName.SUB_AGENT,
        {"id": "busca", "description": "d", "system_prompt": "x"},
        agent_id="busca",
    )
    (_folder(repo) / ".oculta").mkdir()

    assert repo.list_agents() == ["inaki"]
    assert repo.list_sub_agents() == ["busca"]
    assert repo.layer_exists(LayerName.AGENT, agent_id="inaki")
    assert not repo.layer_exists(LayerName.AGENT, agent_id="busca")
    assert repo.layer_exists(LayerName.SUB_AGENT, agent_id="busca")


def test_deleting_agent_removes_its_folder(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENT), agent_id="inaki")

    repo.delete_layer(LayerName.AGENT, agent_id="inaki")
    repo.delete_layer(LayerName.AGENT, agent_id="inaki")  # idempotente

    assert not (_folder(repo) / "inaki").exists()


def test_delete_does_not_touch_private_ext(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENT), agent_id="inaki")
    ext = _folder(repo) / "inaki" / "ext"
    ext.mkdir()
    (ext / "tool.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="ext"):
        repo.delete_layer(LayerName.AGENT, agent_id="inaki")

    assert (_folder(repo) / "inaki" / "SOUL.md").exists()
    assert (ext / "tool.py").exists()


def test_yaml_block_description_is_written_to_frontmatter(
    repo: YamlRepository,
) -> None:
    """ruamel carga ``>``/``|`` como subclases de ``str``: el frontmatter tiene que aceptarlas."""
    from ruamel.yaml import YAML

    data = YAML(typ="rt").load(
        "id: sub1\ndescription: >\n  Busca a fondo\n  y resume.\nsystem_prompt: |\n  Investigá.\n"
    )

    repo.write_layer(LayerName.SUB_AGENT, data, agent_id="sub1")

    layer = repo.read_layer(LayerName.SUB_AGENT, agent_id="sub1")
    assert layer["description"] == "Busca a fondo y resume.\n"
    assert layer["system_prompt"] == "Investigá."


def test_prompt_starting_with_dashes_is_reread(repo: YamlRepository) -> None:
    """Sin frontmatter que escribir, un cuerpo con guiones arriba se leería como frontmatter."""
    layer = {"id": "hr", "name": "hr", "system_prompt": "---\nregla\n---\nx"}

    repo.write_layer(LayerName.AGENT, layer, agent_id="hr")

    assert repo.read_layer(LayerName.AGENT, agent_id="hr")["system_prompt"] == "---\nregla\n---\nx"


def test_delete_ignores_hidden_system_files(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENT), agent_id="inaki")
    (_folder(repo) / "inaki" / ".DS_Store").write_bytes(b"x")

    repo.delete_layer(LayerName.AGENT, agent_id="inaki")

    assert not (_folder(repo) / "inaki").exists()
