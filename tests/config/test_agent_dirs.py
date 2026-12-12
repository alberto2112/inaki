"""El agente como carpeta: ``SOUL.md`` (prompt + frontmatter) y ``config.yaml`` opcional."""

from __future__ import annotations

from pathlib import Path

import pytest

from inaki.config import AgentRegistry
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import write_agent

_GLOBAL_RAW: dict = {
    "llm": {"provider": "openrouter", "model": "anthropic/claude-3-5-haiku"},
    "embedding": {"provider": "e5_onnx", "model_dirname": "models/e5-small"},
    "memories": {"db_filename": "data/inaki.db"},
    "history": {"db_filename": "data/history.db"},
}


def _soul(directory: Path, text: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SOUL.md").write_text(text, encoding="utf-8")


# S1, S2: la carpeta es el agente y SOUL.md lleva prompt e identidad.
def test_main_agent_loads_from_its_folder(tmp_path: Path) -> None:
    _soul(
        tmp_path / "main" / "inaki",
        "---\nname: Iñaki\ndescription: el asistente de casa\n---\nSos Iñaki.\n\nAyudás.\n",
    )

    cfg = AgentRegistry(tmp_path, _GLOBAL_RAW).get("inaki")

    assert cfg.id == "inaki"
    assert cfg.name == "Iñaki"
    assert cfg.description == "el asistente de casa"
    assert cfg.system_prompt == "Sos Iñaki.\n\nAyudás."


# S2: `name` toma el id; en main/ la descripción es opcional y el frontmatter también.
def test_in_main_prompt_is_enough(tmp_path: Path) -> None:
    _soul(tmp_path / "main" / "solo", "Sos un agente mínimo.\n")

    cfg = AgentRegistry(tmp_path, _GLOBAL_RAW).get("solo")

    assert cfg.name == "solo"
    assert cfg.description == ""
    assert cfg.system_prompt == "Sos un agente mínimo."


# S3: config.yaml es opcional; si está, pisa al global con el motor de merge.
def test_config_yaml_overrides_global(tmp_path: Path) -> None:
    write_agent(
        tmp_path,
        "dev",
        {"system_prompt": "x", "llm": {"model": "otro/modelo"}},
    )

    cfg = AgentRegistry(tmp_path, _GLOBAL_RAW).get("dev")

    assert cfg.llm.model == "otro/modelo"
    assert cfg.llm.provider == "openrouter"


# S2: el sub-agente se carga de sub/ y su descripción es obligatoria.
def test_sub_agent_loads_from_sub(tmp_path: Path) -> None:
    write_agent(
        tmp_path,
        "deep-searcher",
        {"description": "busca a fondo", "system_prompt": "Investigá."},
        sub=True,
    )

    registry = AgentRegistry(tmp_path, _GLOBAL_RAW)

    assert registry.is_sub_agent("deep-searcher")
    raw = registry.get_sub_agent_raw("deep-searcher")
    assert raw is not None
    assert raw["name"] == "deep-searcher"
    assert raw["description"] == "busca a fondo"
    assert raw["system_prompt"] == "Investigá."


def test_sub_agent_without_description_does_not_load(tmp_path: Path) -> None:
    _soul(tmp_path / "sub" / "mudo", "Sin frontmatter.\n")

    with pytest.raises(ConfigError, match="description"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


def test_folder_without_soul_does_not_load(tmp_path: Path) -> None:
    (tmp_path / "main" / "vacio").mkdir(parents=True)

    with pytest.raises(ConfigError, match="SOUL.md"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


@pytest.mark.parametrize("key", ["id", "name", "description", "system_prompt"])
def test_identity_and_prompt_do_not_go_in_config_yaml(tmp_path: Path, key: str) -> None:
    directory = write_agent(tmp_path, "dev", {"system_prompt": "x"})
    (directory / "config.yaml").write_text(f"{key}: algo\n", encoding="utf-8")

    with pytest.raises(ConfigError, match=key):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


def test_frontmatter_only_accepts_name_and_description(tmp_path: Path) -> None:
    _soul(tmp_path / "main" / "dev", "---\nname: Dev\nllm:\n  model: x\n---\nhola\n")

    with pytest.raises(ConfigError, match="llm"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


def test_unclosed_frontmatter_does_not_load(tmp_path: Path) -> None:
    _soul(tmp_path / "main" / "dev", "---\nname: Dev\nhola\n")

    with pytest.raises(ConfigError, match="frontmatter"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


# S4: ext/ privado solo en main/.
def test_ext_inside_sub_agent_does_not_load(tmp_path: Path) -> None:
    directory = write_agent(tmp_path, "sub1", {"description": "d", "system_prompt": "x"}, sub=True)
    (directory / "ext").mkdir()

    with pytest.raises(ConfigError, match="ext"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


# S6: el mismo id en main/ y sub/ es error al cargar, nombrando las dos carpetas.
def test_same_id_in_main_and_sub_is_error(tmp_path: Path) -> None:
    write_agent(tmp_path, "gemelo", {"system_prompt": "x"})
    write_agent(tmp_path, "gemelo", {"description": "d", "system_prompt": "y"}, sub=True)

    with pytest.raises(ConfigError) as exc:
        AgentRegistry(tmp_path, _GLOBAL_RAW)

    message = str(exc.value)
    assert str(tmp_path / "main" / "gemelo") in message
    assert str(tmp_path / "sub" / "gemelo") in message


# S7: el layout viejo no arranca en silencio.
def test_old_agent_yaml_aborts_naming_the_new_path(tmp_path: Path) -> None:
    (tmp_path / "inaki.yaml").write_text("id: inaki\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="main/inaki"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


def test_old_sub_agents_folder_aborts(tmp_path: Path) -> None:
    (tmp_path / "sub-agents").mkdir()
    (tmp_path / "sub-agents" / "x.yaml").write_text("id: x\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="sub/"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


def test_hidden_folders_are_ignored(tmp_path: Path) -> None:
    write_agent(tmp_path, "dev", {"system_prompt": "x"})
    (tmp_path / "main" / ".cache").mkdir()

    assert [a.id for a in AgentRegistry(tmp_path, _GLOBAL_RAW).list_all()] == ["dev"]


# S4: el registry expone el ext/ privado de un agente principal.
def test_registry_exposes_private_ext_of_main_agent(tmp_path: Path) -> None:
    with_ext = write_agent(tmp_path, "dev", {"system_prompt": "x"})
    (with_ext / "ext").mkdir()
    write_agent(tmp_path, "otro", {"system_prompt": "y"})

    registry = AgentRegistry(tmp_path, _GLOBAL_RAW)

    assert registry.private_ext("dev") == with_ext / "ext"
    assert registry.private_ext("otro") is None


def test_soul_with_bom_still_reads_frontmatter(tmp_path: Path) -> None:
    directory = tmp_path / "main" / "dev"
    directory.mkdir(parents=True)
    (directory / "SOUL.md").write_bytes("\ufeff---\nname: Dev\n---\nhola\n".encode())

    cfg = AgentRegistry(tmp_path, _GLOBAL_RAW).get("dev")

    assert (cfg.name, cfg.system_prompt) == ("Dev", "hola")
