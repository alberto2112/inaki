"""
Tests de integración para YamlRepository.

Validan el comportamiento de round-trip de ruamel.yaml:
- Archivos con comentarios simples, anidados, listas, anchors y bloques comentados.
- Escritura atómica (tmp → replace).
- Permisos 600 en TODAS las capas (contienen credenciales desde que los
  ``*.secrets.yaml`` dejaron de existir), tanto al crear como al reescribir.
- Idempotencia de delete_layer.
- Manejo de archivos inexistentes (devuelve {}).
- Mutación profunda preservando comentarios de otros campos.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from inaki.config.adapters.yaml_repository import YamlRepository
from inaki.config.ports import LayerName

# Ruta a los fixtures YAML
FIXTURES = Path(__file__).parent / "fixtures"


# ---------------------------------------------------------------------------
# Fixtures de pytest
# ---------------------------------------------------------------------------


@pytest.fixture()
def repo(tmp_path: Path) -> YamlRepository:
    """Repositorio apuntando a un directorio temporal aislado por test."""
    return YamlRepository(config_dir=tmp_path)


@pytest.fixture()
def agents_repo(tmp_path: Path) -> YamlRepository:
    """Repositorio con subdirectorio agents/ pre-creado."""
    (tmp_path / "agents").mkdir()
    return YamlRepository(config_dir=tmp_path)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_fixture(name: str) -> str:
    """Lee el contenido crudo de un fixture YAML."""
    return (FIXTURES / name).read_text(encoding="utf-8")


def _write_layer_from_fixture(repo: YamlRepository, layer: LayerName, fixture: str) -> str:
    """
    Lee un fixture, lo carga con ruamel, y lo escribe como capa global.
    Retorna el contenido original del fixture para comparación.
    """
    original = _load_fixture(fixture)
    # Escribimos el contenido original directamente al path para simular
    # un archivo pre-existente del usuario
    path = repo._layer_path(layer, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(original, encoding="utf-8")
    return original


# ---------------------------------------------------------------------------
# Tests: archivo inexistente
# ---------------------------------------------------------------------------


def test_read_layer_nonexistent_file_returns_empty(repo: YamlRepository) -> None:
    """read_layer devuelve {} si el archivo no existe."""
    result = repo.read_layer(LayerName.GLOBAL)
    assert result == {}


def test_layer_exists_false_if_missing(repo: YamlRepository) -> None:
    """layer_exists devuelve False si el archivo aún no fue creado."""
    assert not repo.layer_exists(LayerName.GLOBAL)


def test_list_agents_empty_if_no_directory(repo: YamlRepository) -> None:
    """list_agents devuelve [] si el directorio de agentes no existe."""
    assert repo.list_agents() == []


# ---------------------------------------------------------------------------
# Tests: escritura básica y lectura
# ---------------------------------------------------------------------------


def test_write_y_read_layer_global(repo: YamlRepository) -> None:
    """Escribe y relée la capa global, los valores deben coincidir."""
    data = {"log_level": "DEBUG", "name": "Test"}
    repo.write_layer(LayerName.GLOBAL, data)
    read_mark = repo.read_layer(LayerName.GLOBAL)
    assert read_mark["log_level"] == "DEBUG"
    assert read_mark["name"] == "Test"


def test_write_creates_file_if_missing(repo: YamlRepository) -> None:
    """write_layer crea el archivo cuando no existe previamente."""
    assert not repo.layer_exists(LayerName.GLOBAL)
    repo.write_layer(LayerName.GLOBAL, {"key": "val"})
    assert repo.layer_exists(LayerName.GLOBAL)


def test_write_new_file_contains_header(repo: YamlRepository) -> None:
    """El archivo creado nuevo debe tener un comentario de header."""
    repo.write_layer(LayerName.GLOBAL, {"x": 1})
    content = repo._layer_path(LayerName.GLOBAL, None).read_text(encoding="utf-8")
    assert "# Generado por inaki\n" in content


# ---------------------------------------------------------------------------
# Tests: permisos 600 en todas las capas
# ---------------------------------------------------------------------------

# Todas las capas pueden contener credenciales desde la erradicación de los
# ``*.secrets.yaml``, así que todas se protegen igual.
_LAYERS = [
    (LayerName.GLOBAL, None),
    (LayerName.AGENT, "general"),
    (LayerName.SUB_AGENT, "researcher"),
]


def _layer_file(repo: YamlRepository, layer: LayerName, agent_id: str | None) -> Path:
    """El fichero que guarda ``providers``: global.yaml o el config.yaml del agente."""
    path = repo._layer_path(layer, agent_id)
    return path if layer is LayerName.GLOBAL else path / "config.yaml"


@pytest.mark.parametrize(("layer", "agent_id"), _LAYERS)
def test_write_creates_layer_with_600_permissions(
    repo: YamlRepository, layer: LayerName, agent_id: str | None
) -> None:
    """Toda capa nueva se crea con permisos 600 — contiene credenciales."""
    repo.write_layer(layer, {"providers": {"groq": {"api_key": "gsk"}}}, agent_id=agent_id)

    path = _layer_file(repo, layer, agent_id)
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600, f"Permisos esperados 0o600, obtenidos: {oct(mode)}"


@pytest.mark.parametrize(("layer", "agent_id"), _LAYERS)
def test_write_tightens_preexisting_lax_permissions(
    repo: YamlRepository, layer: LayerName, agent_id: str | None
) -> None:
    """Reescribir un archivo con permisos laxos lo devuelve a 600.

    Cubre el archivo editado a mano o heredado de una instalación previa a la
    erradicación de los ``*.secrets.yaml``.
    """
    path = _layer_file(repo, layer, agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("providers: {}\n", encoding="utf-8")
    path.chmod(0o644)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644  # precondición

    repo.write_layer(layer, {"providers": {"groq": {"api_key": "gsk"}}}, agent_id=agent_id)

    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600, f"Permisos esperados 0o600, obtenidos: {oct(mode)}"


# ---------------------------------------------------------------------------
# Tests: agentes
# ---------------------------------------------------------------------------


def test_write_y_list_agents(repo: YamlRepository) -> None:
    """Escribe dos agentes y los enumera correctamente."""
    repo.write_layer(LayerName.AGENT, {"id": "dev", "name": "Dev"}, agent_id="dev")
    repo.write_layer(LayerName.AGENT, {"id": "general", "name": "General"}, agent_id="general")
    agents = repo.list_agents()
    assert agents == ["dev", "general"]


def test_empty_agent_id_raises_error(repo: YamlRepository) -> None:
    """Usar agent_id vacío en capas de agente debe levantar ValueError."""
    with pytest.raises(ValueError, match="agent_id"):
        repo.read_layer(LayerName.AGENT, agent_id="")

    with pytest.raises(ValueError, match="agent_id"):
        repo.write_layer(LayerName.AGENT, {}, agent_id=None)


# ---------------------------------------------------------------------------
# Tests: sub-agentes
# ---------------------------------------------------------------------------


def test_list_sub_agents_empty_if_no_directory(repo: YamlRepository) -> None:
    """list_sub_agents devuelve [] si agents/sub/ no existe."""
    assert repo.list_sub_agents() == []


def test_write_y_list_sub_agents(repo: YamlRepository) -> None:
    """Escribe dos sub-agentes y los enumera correctamente."""
    repo.write_layer(LayerName.SUB_AGENT, {"id": "researcher"}, agent_id="researcher")
    repo.write_layer(LayerName.SUB_AGENT, {"id": "summarizer"}, agent_id="summarizer")
    assert repo.list_sub_agents() == ["researcher", "summarizer"]


def test_sub_agent_path_in_subdirectory(repo: YamlRepository) -> None:
    """La capa SUB_AGENT resuelve a la carpeta agents/sub/<id>/, no a agents/main/."""
    path = repo._layer_path(LayerName.SUB_AGENT, "researcher")
    assert path == repo._agents_dir / "sub" / "researcher"


def test_agents_and_subagents_do_not_mix(repo: YamlRepository) -> None:
    """list_agents no ve sub-agentes y list_sub_agents no ve agentes regulares."""
    repo.write_layer(LayerName.AGENT, {"id": "dev"}, agent_id="dev")
    repo.write_layer(LayerName.SUB_AGENT, {"id": "researcher"}, agent_id="researcher")

    assert repo.list_agents() == ["dev"]
    assert repo.list_sub_agents() == ["researcher"]


def test_delete_sub_agent_layer(repo: YamlRepository) -> None:
    """Elimina una capa de sub-agente por id."""
    repo.write_layer(LayerName.SUB_AGENT, {"id": "researcher"}, agent_id="researcher")
    assert repo.layer_exists(LayerName.SUB_AGENT, "researcher")
    repo.delete_layer(LayerName.SUB_AGENT, "researcher")
    assert not repo.layer_exists(LayerName.SUB_AGENT, "researcher")
    assert "researcher" not in repo.list_sub_agents()


# ---------------------------------------------------------------------------
# Tests: delete_layer
# ---------------------------------------------------------------------------


def test_delete_layer_removes_file(repo: YamlRepository) -> None:
    """delete_layer elimina el archivo existente."""
    repo.write_layer(LayerName.GLOBAL, {"key": "val"})
    assert repo.layer_exists(LayerName.GLOBAL)
    repo.delete_layer(LayerName.GLOBAL)
    assert not repo.layer_exists(LayerName.GLOBAL)


def test_delete_layer_idempotent(repo: YamlRepository) -> None:
    """delete_layer es no-op si el archivo no existe — no lanza error."""
    repo.delete_layer(LayerName.GLOBAL)  # archivo no existe
    repo.delete_layer(LayerName.GLOBAL)  # segunda vez también ok


def test_delete_agent_layer(agents_repo: YamlRepository) -> None:
    """Elimina una capa de agente por id."""
    agents_repo.write_layer(LayerName.AGENT, {"id": "test"}, agent_id="test")
    assert agents_repo.layer_exists(LayerName.AGENT, "test")
    agents_repo.delete_layer(LayerName.AGENT, "test")
    assert not agents_repo.layer_exists(LayerName.AGENT, "test")
    # El agente desaparece de la lista
    assert "test" not in agents_repo.list_agents()


# ---------------------------------------------------------------------------
# Tests: round-trip — simple
# ---------------------------------------------------------------------------


def test_round_trip_simple_byte_identical(repo: YamlRepository) -> None:
    """
    Carga un YAML simple, lo escribe sin cambios, y verifica que el resultado
    es byte-idéntico al original.
    """
    original = _write_layer_from_fixture(repo, LayerName.GLOBAL, "simple.yaml")
    data = repo.read_layer(LayerName.GLOBAL)
    repo.write_layer(LayerName.GLOBAL, data)
    result = repo._layer_path(LayerName.GLOBAL, None).read_text(encoding="utf-8")
    assert result == original, "El round-trip alteró el contenido del archivo"


def test_round_trip_simple_preserves_comments_after_mutation(repo: YamlRepository) -> None:
    """
    Muta un campo del YAML simple y verifica que los comentarios de los
    otros campos se preservan intactos.
    """
    _write_layer_from_fixture(repo, LayerName.GLOBAL, "simple.yaml")
    data = repo.read_layer(LayerName.GLOBAL)
    data["version"] = 99
    repo.write_layer(LayerName.GLOBAL, data)
    content = repo._layer_path(LayerName.GLOBAL, None).read_text(encoding="utf-8")
    assert "version: 99" in content
    assert "# Nivel de log del sistema" in content
    assert "# Nombre para mostrar al usuario" in content
    assert "# Versión de la config" in content


# ---------------------------------------------------------------------------
# Tests: round-trip — nested
# ---------------------------------------------------------------------------


def test_round_trip_nested_byte_identical(repo: YamlRepository) -> None:
    """Round-trip byte-idéntico para YAML anidado con comentarios."""
    original = _write_layer_from_fixture(repo, LayerName.GLOBAL, "nested.yaml")
    data = repo.read_layer(LayerName.GLOBAL)
    repo.write_layer(LayerName.GLOBAL, data)
    result = repo._layer_path(LayerName.GLOBAL, None).read_text(encoding="utf-8")
    assert result == original


def test_round_trip_nested_deep_leaf_mutation(repo: YamlRepository) -> None:
    """
    Muta una clave hoja profunda (llm.model) y verifica que los comentarios
    del bloque app y del resto de llm se mantienen.
    """
    _write_layer_from_fixture(repo, LayerName.GLOBAL, "nested.yaml")
    data = repo.read_layer(LayerName.GLOBAL)
    data["llm"]["model"] = "gpt-4o"
    repo.write_layer(LayerName.GLOBAL, data)
    content = repo._layer_path(LayerName.GLOBAL, None).read_text(encoding="utf-8")
    assert "model: gpt-4o" in content
    assert "# Bloque de configuración del LLM" in content
    assert "# Bloque de configuración de la aplicación" in content
    assert "# Provider externo a usar" in content


# ---------------------------------------------------------------------------
# Tests: round-trip — listas
# ---------------------------------------------------------------------------


def test_round_trip_lists_byte_identical(repo: YamlRepository) -> None:
    """Round-trip byte-idéntico para YAML con listas y dicts dentro."""
    original = _write_layer_from_fixture(repo, LayerName.GLOBAL, "with_lists.yaml")
    data = repo.read_layer(LayerName.GLOBAL)
    repo.write_layer(LayerName.GLOBAL, data)
    result = repo._layer_path(LayerName.GLOBAL, None).read_text(encoding="utf-8")
    assert result == original


def test_round_trip_lists_mutation_preserves_comments(repo: YamlRepository) -> None:
    """
    Agrega un proveedor y verifica que los comentarios de los proveedores
    existentes se mantienen.
    """
    _write_layer_from_fixture(repo, LayerName.GLOBAL, "with_lists.yaml")
    data = repo.read_layer(LayerName.GLOBAL)
    # Modifica un valor existente
    data["providers"]["openai"]["api_key"] = "sk-nuevo-key"
    repo.write_layer(LayerName.GLOBAL, data)
    content = repo._layer_path(LayerName.GLOBAL, None).read_text(encoding="utf-8")
    assert "sk-nuevo-key" in content
    assert "# OpenRouter — acceso a múltiples modelos" in content
    assert "# Groq — inferencia ultra-rápida" in content


# ---------------------------------------------------------------------------
# Tests: round-trip — anchors
# ---------------------------------------------------------------------------


def test_round_trip_anchors_byte_identical(repo: YamlRepository) -> None:
    """Round-trip byte-idéntico para YAML con anchors y merge keys."""
    original = _write_layer_from_fixture(repo, LayerName.GLOBAL, "with_anchors.yaml")
    data = repo.read_layer(LayerName.GLOBAL)
    repo.write_layer(LayerName.GLOBAL, data)
    result = repo._layer_path(LayerName.GLOBAL, None).read_text(encoding="utf-8")
    assert result == original


# ---------------------------------------------------------------------------
# Tests: round-trip — bloque comentado (caso principal del usuario)
# ---------------------------------------------------------------------------


def test_round_trip_commented_block_byte_identical(repo: YamlRepository) -> None:
    """
    El caso de uso principal: el usuario tiene bloques comentados como
    alternativas (``# llm: ...``) y el round-trip NO debe tocarlos.
    """
    original = _write_layer_from_fixture(repo, LayerName.GLOBAL, "commented_block.yaml")
    data = repo.read_layer(LayerName.GLOBAL)
    repo.write_layer(LayerName.GLOBAL, data)
    result = repo._layer_path(LayerName.GLOBAL, None).read_text(encoding="utf-8")
    assert result == original


def test_round_trip_commented_block_preserved_after_mutation(repo: YamlRepository) -> None:
    """
    Muta llm.model (la clave activa) y verifica que el bloque comentado
    ``# llm: ... # provider: groq`` se mantiene intacto.
    """
    _write_layer_from_fixture(repo, LayerName.GLOBAL, "commented_block.yaml")
    data = repo.read_layer(LayerName.GLOBAL)
    data["llm"]["model"] = "gpt-4-turbo"
    repo.write_layer(LayerName.GLOBAL, data)
    content = repo._layer_path(LayerName.GLOBAL, None).read_text(encoding="utf-8")
    # La mutación se aplicó
    assert "model: gpt-4-turbo" in content
    # El bloque comentado se preservó
    assert "# llm:" in content
    assert "#   provider: groq" in content
    assert "#   model: llama3-70b-8192" in content
    # El bloque comentado de embedding también se preservó
    assert "# embedding:" in content
    assert "#   provider: openai" in content


# ---------------------------------------------------------------------------
# Tests: render_yaml
# ---------------------------------------------------------------------------


def test_render_yaml_does_not_write_to_disk(repo: YamlRepository) -> None:
    """render_yaml devuelve string sin crear ningún archivo."""
    result = repo.render_yaml({"key": "value", "nested": {"a": 1}})
    assert "key: value" in result
    assert not repo.layer_exists(LayerName.GLOBAL)


def test_render_yaml_flat_dict(repo: YamlRepository) -> None:
    """render_yaml funciona con dicts planos básicos."""
    result = repo.render_yaml({"log_level": "INFO"})
    assert "log_level: INFO" in result


# ---------------------------------------------------------------------------
# Tests: IConfigRepository protocol check
# ---------------------------------------------------------------------------


def test_yaml_repository_implements_protocol(repo: YamlRepository) -> None:
    """YamlRepository debe ser una instancia del protocolo IConfigRepository."""
    from inaki.config.ports import IConfigRepository

    assert isinstance(repo, IConfigRepository)
