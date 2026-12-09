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

_AGENTE = {
    "id": "inaki",
    "name": "Iñaki",
    "description": "el asistente de casa",
    "system_prompt": "Sos Iñaki.\n\nAyudás.",
    "llm": {"model": "otro/modelo"},
}


@pytest.fixture
def repo(tmp_path: Path) -> YamlRepository:
    return YamlRepository(tmp_path / "config", tmp_path / "agents")


def _carpeta(repo: YamlRepository, sub: bool = False) -> Path:
    return repo._agents_dir / ("sub" if sub else "main")


def test_escribir_un_agente_reparte_soul_y_config(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENTE), agent_id="inaki")

    carpeta = _carpeta(repo) / "inaki"
    soul = (carpeta / "SOUL.md").read_text(encoding="utf-8")
    assert soul.startswith("---\n")
    assert "name: Iñaki" in soul
    assert "description: el asistente de casa" in soul
    assert soul.rstrip().endswith("Sos Iñaki.\n\nAyudás.")
    config = (carpeta / "config.yaml").read_text(encoding="utf-8")
    assert "otro/modelo" in config
    for clave in ("id:", "name:", "description:", "system_prompt:"):
        assert clave not in config


def test_leer_un_agente_lo_recompone(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENTE), agent_id="inaki")

    assert dict(repo.read_layer(LayerName.AGENT, agent_id="inaki")) == _AGENTE


def test_lo_escrito_carga_con_el_loader(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENTE), agent_id="inaki")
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


def test_reescribir_preserva_los_comentarios_de_config(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENTE), agent_id="inaki")
    config = _carpeta(repo) / "inaki" / "config.yaml"
    config.write_text("# mi comentario\nllm:\n  model: otro/modelo  # al lado\n", encoding="utf-8")

    capa = repo.read_layer(LayerName.AGENT, agent_id="inaki")
    capa["llm"]["model"] = "tercero/modelo"
    repo.write_layer(LayerName.AGENT, capa, agent_id="inaki")

    texto = config.read_text(encoding="utf-8")
    assert "# mi comentario" in texto
    assert "# al lado" in texto
    assert "tercero/modelo" in texto


def test_sin_config_no_queda_config_yaml(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENTE), agent_id="inaki")
    sin_config = {k: v for k, v in _AGENTE.items() if k != "llm"}

    repo.write_layer(LayerName.AGENT, sin_config, agent_id="inaki")

    assert not (_carpeta(repo) / "inaki" / "config.yaml").exists()
    assert dict(repo.read_layer(LayerName.AGENT, agent_id="inaki")) == sin_config


def test_los_defaults_de_identidad_no_se_escriben(repo: YamlRepository) -> None:
    """``name`` igual al id y ``description`` vacía son lo que el loader ya asume."""
    repo.write_layer(
        LayerName.AGENT,
        {"id": "solo", "name": "solo", "description": "", "system_prompt": "hola"},
        agent_id="solo",
    )

    assert (_carpeta(repo) / "solo" / "SOUL.md").read_text(encoding="utf-8") == "hola\n"


def test_un_id_distinto_de_la_carpeta_no_se_escribe(repo: YamlRepository) -> None:
    with pytest.raises(ValueError, match="otro"):
        repo.write_layer(LayerName.AGENT, {**_AGENTE, "id": "otro"}, agent_id="inaki")

    assert not (_carpeta(repo) / "inaki").exists()


def test_los_dos_ficheros_quedan_con_permisos_600(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENTE), agent_id="inaki")

    for nombre in ("SOUL.md", "config.yaml"):
        modo = stat.S_IMODE((_carpeta(repo) / "inaki" / nombre).stat().st_mode)
        assert modo == 0o600, nombre


def test_listar_y_existir_por_carpeta(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENTE), agent_id="inaki")
    repo.write_layer(
        LayerName.SUB_AGENT,
        {"id": "busca", "description": "d", "system_prompt": "x"},
        agent_id="busca",
    )
    (_carpeta(repo) / ".oculta").mkdir()

    assert repo.list_agents() == ["inaki"]
    assert repo.list_sub_agents() == ["busca"]
    assert repo.layer_exists(LayerName.AGENT, agent_id="inaki")
    assert not repo.layer_exists(LayerName.AGENT, agent_id="busca")
    assert repo.layer_exists(LayerName.SUB_AGENT, agent_id="busca")


def test_borrar_un_agente_quita_su_carpeta(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENTE), agent_id="inaki")

    repo.delete_layer(LayerName.AGENT, agent_id="inaki")
    repo.delete_layer(LayerName.AGENT, agent_id="inaki")  # idempotente

    assert not (_carpeta(repo) / "inaki").exists()


def test_borrar_no_toca_un_ext_privado(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENTE), agent_id="inaki")
    ext = _carpeta(repo) / "inaki" / "ext"
    ext.mkdir()
    (ext / "tool.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="ext"):
        repo.delete_layer(LayerName.AGENT, agent_id="inaki")

    assert (_carpeta(repo) / "inaki" / "SOUL.md").exists()
    assert (ext / "tool.py").exists()


def test_una_descripcion_en_bloque_de_yaml_se_escribe_al_frontmatter(
    repo: YamlRepository,
) -> None:
    """ruamel carga ``>``/``|`` como subclases de ``str``: el frontmatter tiene que aceptarlas."""
    from ruamel.yaml import YAML

    datos = YAML(typ="rt").load(
        "id: sub1\ndescription: >\n  Busca a fondo\n  y resume.\nsystem_prompt: |\n  Investigá.\n"
    )

    repo.write_layer(LayerName.SUB_AGENT, datos, agent_id="sub1")

    capa = repo.read_layer(LayerName.SUB_AGENT, agent_id="sub1")
    assert capa["description"] == "Busca a fondo y resume.\n"
    assert capa["system_prompt"] == "Investigá."


def test_un_prompt_que_empieza_con_guiones_se_relee(repo: YamlRepository) -> None:
    """Sin frontmatter que escribir, un cuerpo con guiones arriba se leería como frontmatter."""
    capa = {"id": "hr", "name": "hr", "system_prompt": "---\nregla\n---\nx"}

    repo.write_layer(LayerName.AGENT, capa, agent_id="hr")

    assert repo.read_layer(LayerName.AGENT, agent_id="hr")["system_prompt"] == "---\nregla\n---\nx"


def test_borrar_ignora_los_ficheros_ocultos_del_sistema(repo: YamlRepository) -> None:
    repo.write_layer(LayerName.AGENT, dict(_AGENTE), agent_id="inaki")
    (_carpeta(repo) / "inaki" / ".DS_Store").write_bytes(b"x")

    repo.delete_layer(LayerName.AGENT, agent_id="inaki")

    assert not (_carpeta(repo) / "inaki").exists()
