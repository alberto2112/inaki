"""Tests unitarios para UpsertProviderUseCase."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from inaki.config.ports import IConfigRepository, LayerName
from inaki.config.use_cases.upsert_provider import UpsertProviderUseCase


@pytest.fixture()
def repo() -> MagicMock:
    repo = MagicMock(spec=IConfigRepository)
    # Why: side_effect con lambda para devolver instancias distintas en cada llamada.
    # Si se usa return_value={}, el mismo objeto dict es mutado entre lecturas
    # sucesivas, rompiendo las assertions sobre el contenido escrito.
    repo.read_layer.side_effect = lambda *args, **kwargs: {}
    return repo


def test_api_key_va_a_global(repo: MagicMock) -> None:
    """La api_key se escribe en GLOBAL, en la misma entrada que el resto."""
    uc = UpsertProviderUseCase(repo)
    uc.execute("groq", type="groq", api_key="sk-secret")

    # Ya no hay capa de secrets: la única escritura es en global.yaml
    layers_written = [c[0][0] for c in repo.write_layer.call_args_list]
    assert layers_written == [LayerName.GLOBAL]

    global_write = next(
        c[0][1] for c in repo.write_layer.call_args_list if c[0][0] == LayerName.GLOBAL
    )
    entry = global_write["providers"]["groq"]
    assert entry["api_key"] == "sk-secret"
    assert entry["type"] == "groq"


def test_api_key_in_global_has_correct_value(repo: MagicMock) -> None:
    """El valor de api_key en global.yaml es el que se pasó."""
    uc = UpsertProviderUseCase(repo)
    uc.execute("openai", api_key="sk-openai-key")

    global_write = next(
        c[0][1] for c in repo.write_layer.call_args_list if c[0][0] == LayerName.GLOBAL
    )
    assert global_write["providers"]["openai"]["api_key"] == "sk-openai-key"


def test_without_api_key_does_not_write_the_field(repo: MagicMock) -> None:
    """Si api_key=None, la entrada no declara el campo."""
    uc = UpsertProviderUseCase(repo)
    uc.execute("ollama", type="ollama")

    global_write = next(
        c[0][1] for c in repo.write_layer.call_args_list if c[0][0] == LayerName.GLOBAL
    )
    assert "api_key" not in global_write["providers"]["ollama"]


def test_type_y_base_url_van_a_global(repo: MagicMock) -> None:
    """type y base_url se escriben en GLOBAL."""
    uc = UpsertProviderUseCase(repo)
    uc.execute("groq", type="groq", base_url="https://custom.groq.com")

    global_write = next(
        c[0][1] for c in repo.write_layer.call_args_list if c[0][0] == LayerName.GLOBAL
    )
    entry = global_write["providers"]["groq"]
    assert entry["type"] == "groq"
    assert entry["base_url"] == "https://custom.groq.com"


def test_existing_api_key_is_preserved_when_updating_other_fields(repo: MagicMock) -> None:
    """Actualizar type/base_url NO borra la api_key que ya vive en global.yaml."""
    import copy

    data = {LayerName.GLOBAL: {"providers": {"groq": {"type": "groq", "api_key": "gsk_viva"}}}}
    repo.read_layer.side_effect = lambda layer, **_: copy.deepcopy(data.get(layer, {}))

    uc = UpsertProviderUseCase(repo)
    uc.execute("groq", type="groq-v2")

    global_write = next(
        c[0][1] for c in repo.write_layer.call_args_list if c[0][0] == LayerName.GLOBAL
    )
    entry = global_write["providers"]["groq"]
    assert entry["api_key"] == "gsk_viva"
    assert entry["type"] == "groq-v2"


def test_empty_api_key_does_not_overwrite_existing(repo: MagicMock) -> None:
    """``api_key=""`` equivale a no pasarla — no borra la credencial guardada."""
    import copy

    data = {LayerName.GLOBAL: {"providers": {"groq": {"api_key": "gsk_viva"}}}}
    repo.read_layer.side_effect = lambda layer, **_: copy.deepcopy(data.get(layer, {}))

    uc = UpsertProviderUseCase(repo)
    uc.execute("groq", api_key="")

    global_write = next(
        c[0][1] for c in repo.write_layer.call_args_list if c[0][0] == LayerName.GLOBAL
    )
    assert global_write["providers"]["groq"]["api_key"] == "gsk_viva"


def test_upsert_preserves_unmodified_fields(repo: MagicMock) -> None:
    """Los campos existentes que no se pasan no se eliminan."""
    import copy

    data = {
        LayerName.GLOBAL: {"providers": {"groq": {"type": "groq", "base_url": "https://old.url"}}}
    }
    repo.read_layer.side_effect = lambda layer, **_: copy.deepcopy(data.get(layer, {}))

    uc = UpsertProviderUseCase(repo)
    # Solo actualizamos type, no base_url
    uc.execute("groq", type="groq-new")

    global_write = next(
        c[0][1] for c in repo.write_layer.call_args_list if c[0][0] == LayerName.GLOBAL
    )
    assert global_write["providers"]["groq"]["base_url"] == "https://old.url"
