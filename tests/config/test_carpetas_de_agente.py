"""El agente como carpeta: ``SOUL.md`` (prompt + frontmatter) y ``config.yaml`` opcional."""

from __future__ import annotations

from pathlib import Path

import pytest

from inaki.config import AgentRegistry
from inaki.shared.errors import ConfigError
from tests.agentes_en_disco import escribir_agente

_GLOBAL_RAW: dict = {
    "llm": {"provider": "openrouter", "model": "anthropic/claude-3-5-haiku"},
    "embedding": {"provider": "e5_onnx", "model_dirname": "models/e5-small"},
    "memories": {"db_filename": "data/inaki.db"},
    "history": {"db_filename": "data/history.db"},
}


def _soul(carpeta: Path, texto: str) -> None:
    carpeta.mkdir(parents=True, exist_ok=True)
    (carpeta / "SOUL.md").write_text(texto, encoding="utf-8")


# S1, S2: la carpeta es el agente y SOUL.md lleva prompt e identidad.
def test_un_agente_principal_se_carga_de_su_carpeta(tmp_path: Path) -> None:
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
def test_en_main_alcanza_con_el_prompt(tmp_path: Path) -> None:
    _soul(tmp_path / "main" / "solo", "Sos un agente mínimo.\n")

    cfg = AgentRegistry(tmp_path, _GLOBAL_RAW).get("solo")

    assert cfg.name == "solo"
    assert cfg.description == ""
    assert cfg.system_prompt == "Sos un agente mínimo."


# S3: config.yaml es opcional; si está, pisa al global con el motor de merge.
def test_config_yaml_pisa_al_global(tmp_path: Path) -> None:
    escribir_agente(
        tmp_path,
        "dev",
        {"system_prompt": "x", "llm": {"model": "otro/modelo"}},
    )

    cfg = AgentRegistry(tmp_path, _GLOBAL_RAW).get("dev")

    assert cfg.llm.model == "otro/modelo"
    assert cfg.llm.provider == "openrouter"


# S2: el sub-agente se carga de sub/ y su descripción es obligatoria.
def test_un_sub_agente_se_carga_de_sub(tmp_path: Path) -> None:
    escribir_agente(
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


def test_un_sub_agente_sin_descripcion_no_carga(tmp_path: Path) -> None:
    _soul(tmp_path / "sub" / "mudo", "Sin frontmatter.\n")

    with pytest.raises(ConfigError, match="description"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


def test_una_carpeta_sin_soul_no_carga(tmp_path: Path) -> None:
    (tmp_path / "main" / "vacio").mkdir(parents=True)

    with pytest.raises(ConfigError, match="SOUL.md"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


@pytest.mark.parametrize("clave", ["id", "name", "description", "system_prompt"])
def test_la_identidad_y_el_prompt_no_van_en_config_yaml(tmp_path: Path, clave: str) -> None:
    carpeta = escribir_agente(tmp_path, "dev", {"system_prompt": "x"})
    (carpeta / "config.yaml").write_text(f"{clave}: algo\n", encoding="utf-8")

    with pytest.raises(ConfigError, match=clave):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


def test_el_frontmatter_solo_acepta_name_y_description(tmp_path: Path) -> None:
    _soul(tmp_path / "main" / "dev", "---\nname: Dev\nllm:\n  model: x\n---\nhola\n")

    with pytest.raises(ConfigError, match="llm"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


def test_un_frontmatter_sin_cierre_no_carga(tmp_path: Path) -> None:
    _soul(tmp_path / "main" / "dev", "---\nname: Dev\nhola\n")

    with pytest.raises(ConfigError, match="frontmatter"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


# S4: ext/ privado solo en main/.
def test_un_ext_dentro_de_un_sub_agente_no_carga(tmp_path: Path) -> None:
    carpeta = escribir_agente(
        tmp_path, "sub1", {"description": "d", "system_prompt": "x"}, sub=True
    )
    (carpeta / "ext").mkdir()

    with pytest.raises(ConfigError, match="ext"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


# S6: el mismo id en main/ y sub/ es error al cargar, nombrando las dos carpetas.
def test_el_mismo_id_en_main_y_sub_es_error(tmp_path: Path) -> None:
    escribir_agente(tmp_path, "gemelo", {"system_prompt": "x"})
    escribir_agente(tmp_path, "gemelo", {"description": "d", "system_prompt": "y"}, sub=True)

    with pytest.raises(ConfigError) as exc:
        AgentRegistry(tmp_path, _GLOBAL_RAW)

    mensaje = str(exc.value)
    assert str(tmp_path / "main" / "gemelo") in mensaje
    assert str(tmp_path / "sub" / "gemelo") in mensaje


# S7: el layout viejo no arranca en silencio.
def test_un_yaml_de_agente_viejo_aborta_nombrando_la_ruta_nueva(tmp_path: Path) -> None:
    (tmp_path / "inaki.yaml").write_text("id: inaki\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="main/inaki"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


def test_la_carpeta_sub_agents_vieja_aborta(tmp_path: Path) -> None:
    (tmp_path / "sub-agents").mkdir()
    (tmp_path / "sub-agents" / "x.yaml").write_text("id: x\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="sub/"):
        AgentRegistry(tmp_path, _GLOBAL_RAW)


def test_las_carpetas_ocultas_se_ignoran(tmp_path: Path) -> None:
    escribir_agente(tmp_path, "dev", {"system_prompt": "x"})
    (tmp_path / "main" / ".cache").mkdir()

    assert [a.id for a in AgentRegistry(tmp_path, _GLOBAL_RAW).list_all()] == ["dev"]


# S4: el registry expone el ext/ privado de un agente principal.
def test_el_registry_expone_el_ext_privado_de_un_agente_principal(tmp_path: Path) -> None:
    con_ext = escribir_agente(tmp_path, "dev", {"system_prompt": "x"})
    (con_ext / "ext").mkdir()
    escribir_agente(tmp_path, "otro", {"system_prompt": "y"})

    registry = AgentRegistry(tmp_path, _GLOBAL_RAW)

    assert registry.ext_privado("dev") == con_ext / "ext"
    assert registry.ext_privado("otro") is None


def test_un_soul_con_bom_lee_igual_el_frontmatter(tmp_path: Path) -> None:
    carpeta = tmp_path / "main" / "dev"
    carpeta.mkdir(parents=True)
    (carpeta / "SOUL.md").write_bytes("\ufeff---\nname: Dev\n---\nhola\n".encode())

    cfg = AgentRegistry(tmp_path, _GLOBAL_RAW).get("dev")

    assert (cfg.name, cfg.system_prompt) == ("Dev", "hola")
