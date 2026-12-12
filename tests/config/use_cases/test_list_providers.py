"""Tests unitarios para ListProvidersUseCase."""

from __future__ import annotations

from unittest.mock import MagicMock

from inaki.config.ports import IConfigRepository, LayerName
from inaki.config.use_cases.list_providers import ListProvidersUseCase, ProviderInfo


def _repo_with_data(global_data: dict) -> MagicMock:
    repo = MagicMock(spec=IConfigRepository)

    def read_layer(layer: LayerName, agent_id: str | None = None) -> dict:
        if layer == LayerName.GLOBAL:
            return global_data
        return {}

    repo.read_layer.side_effect = read_layer
    return repo


def test_lists_providers_without_api_key() -> None:
    """Los providers se devuelven SIN el valor de la api_key.

    La credencial vive en la misma entrada de ``global.yaml`` que el resto de
    los campos, así que el filtrado es responsabilidad del use case.
    """
    repo = _repo_with_data(
        global_data={
            "providers": {
                "groq": {
                    "type": "groq",
                    "base_url": "https://api.groq.com",
                    "api_key": "gsk_secret",
                }
            }
        },
    )
    uc = ListProvidersUseCase(repo)
    result = uc.execute()

    assert len(result) == 1
    groq = result[0]
    assert isinstance(groq, ProviderInfo)
    assert groq.key == "groq"
    assert groq.type == "groq"
    assert groq.base_url == "https://api.groq.com"
    # ProviderInfo no expone la credencial, solo si está definida
    assert not hasattr(groq, "api_key")
    assert groq.has_api_key is True


def test_has_api_key_true_when_it_exists_in_global() -> None:
    """tiene_api_key=True si la api_key está en la entrada de global.yaml."""
    repo = _repo_with_data(
        global_data={"providers": {"openai": {"type": "openai", "api_key": "sk-xxx"}}},
    )
    uc = ListProvidersUseCase(repo)
    result = uc.execute()

    assert result[0].has_api_key is True


def test_has_api_key_false_when_it_does_not_exist() -> None:
    """tiene_api_key=False si la entrada no declara api_key."""
    repo = _repo_with_data(
        global_data={"providers": {"ollama": {"type": "ollama"}}},
    )
    uc = ListProvidersUseCase(repo)
    result = uc.execute()

    assert result[0].has_api_key is False


def test_empty_list_without_exception() -> None:
    """Sin providers devuelve lista vacía sin error."""
    repo = _repo_with_data({})
    uc = ListProvidersUseCase(repo)
    assert uc.execute() == []


def test_lists_all_providers_from_global() -> None:
    """Todos los providers del registry aparecen, con o sin credencial."""
    repo = _repo_with_data(
        global_data={
            "providers": {
                "groq": {"type": "groq"},
                "openai": {"api_key": "sk"},
            }
        },
    )
    uc = ListProvidersUseCase(repo)
    result = uc.execute()

    keys = {p.key for p in result}
    assert keys == {"groq", "openai"}


def test_only_reads_global_layer() -> None:
    """El registry vive entero en global.yaml — no hay otra capa que leer."""
    repo = _repo_with_data({"providers": {"groq": {"type": "groq"}}})
    uc = ListProvidersUseCase(repo)
    uc.execute()

    layers_read = [call[0][0] for call in repo.read_layer.call_args_list]
    assert layers_read == [LayerName.GLOBAL]


def test_result_sorted_by_key() -> None:
    """Los providers se retornan ordenados alfabéticamente por key."""
    repo = _repo_with_data(
        global_data={
            "providers": {
                "zz-provider": {},
                "aa-provider": {},
                "mm-provider": {},
            }
        },
    )
    uc = ListProvidersUseCase(repo)
    result = uc.execute()

    assert [p.key for p in result] == ["aa-provider", "mm-provider", "zz-provider"]
