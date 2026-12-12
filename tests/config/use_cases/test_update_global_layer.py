"""Tests unitarios para UpdateGlobalLayerUseCase."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from inaki.config.ports import IConfigRepository, LayerName
from inaki.config.use_cases.intent import TristateField, TristateValue
from inaki.config.use_cases.update_global_layer import UpdateGlobalLayerUseCase


@pytest.fixture()
def repo() -> MagicMock:
    repo = MagicMock(spec=IConfigRepository)
    repo.read_layer.return_value = {}
    return repo


def test_writes_to_global_layer_by_default(repo: MagicMock) -> None:
    """Sin pasar layer, escribe en LayerName.GLOBAL."""
    uc = UpdateGlobalLayerUseCase(repo)
    uc.execute({"llm": {"model": "nuevo-modelo"}})

    layer_written = repo.write_layer.call_args[0][0]
    assert layer_written == LayerName.GLOBAL


def test_credentials_go_to_global_layer(repo: MagicMock) -> None:
    """Las credenciales se escriben en GLOBAL — ya no hay capa de secrets."""
    uc = UpdateGlobalLayerUseCase(repo)
    uc.execute({"providers": {"groq": {"api_key": "k"}}})

    layer_written, data_written, *_ = repo.write_layer.call_args[0]
    assert layer_written == LayerName.GLOBAL
    assert data_written["providers"]["groq"]["api_key"] == "k"


def test_merge_over_existing_data(repo: MagicMock) -> None:
    """Los cambios se mergean con los datos existentes, sin borrar campos no modificados."""
    repo.read_layer.return_value = {
        "llm": {"model": "viejo", "temperature": 0.7},
        "app": {"name": "Inaki"},
    }
    uc = UpdateGlobalLayerUseCase(repo)
    uc.execute({"llm": {"model": "nuevo"}})

    data_written = repo.write_layer.call_args[0][1]
    assert data_written["llm"]["model"] == "nuevo"
    assert data_written["llm"]["temperature"] == 0.7
    assert data_written["app"]["name"] == "Inaki"


def test_deletes_key_with_tristate_inherit_field(repo: MagicMock) -> None:
    """Capacidad nueva: la capa global ahora soporta borrar una clave vía
    ``CampoTriestado(INHERIT)`` (antes solo el carril de agente lo hacía)."""
    repo.read_layer.return_value = {"llm": {"model": "x", "temperature": 0.7}}
    uc = UpdateGlobalLayerUseCase(repo)
    uc.execute({"llm": {"temperature": TristateField(TristateValue.INHERIT)}})

    written = repo.write_layer.call_args[0][1]
    assert "temperature" not in written["llm"]
    assert written["llm"]["model"] == "x"


def test_deletes_whole_nested_section(repo: MagicMock) -> None:
    """Borrar una sub-sección entera poda solo esa rama, deja el resto intacto."""
    repo.read_layer.return_value = {
        "channels": {"telegram": {"token": "T", "groups": {"behavior": "autonomous"}}}
    }
    uc = UpdateGlobalLayerUseCase(repo)
    uc.execute({"channels": {"telegram": {"groups": TristateField(TristateValue.INHERIT)}}})

    telegram = repo.write_layer.call_args[0][1]["channels"]["telegram"]
    assert "groups" not in telegram
    assert telegram["token"] == "T"


def test_adds_empty_section(repo: MagicMock) -> None:
    """Añadir una sección la crea como ``{}`` (defaults los aplica Pydantic al cargar)."""
    repo.read_layer.return_value = {}
    uc = UpdateGlobalLayerUseCase(repo)
    uc.execute({"channels": {"telegram": {}}})

    written = repo.write_layer.call_args[0][1]
    assert written["channels"]["telegram"] == {}


@pytest.mark.parametrize("layer", [LayerName.AGENT, LayerName.SUB_AGENT])
def test_agent_layer_raises_error(repo: MagicMock, layer: LayerName) -> None:
    """GLOBAL es la única capa aceptada: cualquier otra lanza ValueError."""
    uc = UpdateGlobalLayerUseCase(repo)
    with pytest.raises(ValueError, match="solo acepta la capa global"):
        uc.execute({}, layer=layer)

    repo.write_layer.assert_not_called()


def test_reads_correct_layer_before_writing(repo: MagicMock) -> None:
    """Lee la capa global antes de escribir para hacer el merge."""
    uc = UpdateGlobalLayerUseCase(repo)
    uc.execute({}, layer=LayerName.GLOBAL)

    repo.read_layer.assert_called_once_with(LayerName.GLOBAL)
