"""Tests unitarios para DeleteProviderUseCase."""

from __future__ import annotations

from unittest.mock import MagicMock

from inaki.config.ports import IConfigRepository, LayerName
from inaki.config.use_cases.delete_provider import DeleteProviderUseCase


def _repo_with_providers(global_providers: dict) -> MagicMock:
    repo = MagicMock(spec=IConfigRepository)

    def read_layer(layer: LayerName, agent_id: str | None = None) -> dict:
        if layer == LayerName.GLOBAL:
            return {"providers": dict(global_providers)}
        return {}

    repo.read_layer.side_effect = read_layer
    return repo


def test_deletes_provider_from_global() -> None:
    """El provider se elimina de global.yaml."""
    repo = _repo_with_providers(
        {"groq": {"type": "groq"}, "openai": {"type": "openai"}},
    )
    uc = DeleteProviderUseCase(repo)
    uc.execute("groq")

    global_write = next(
        c[0][1] for c in repo.write_layer.call_args_list if c[0][0] == LayerName.GLOBAL
    )
    assert "groq" not in global_write["providers"]
    assert "openai" in global_write["providers"]


def test_deletes_whole_entry_including_api_key() -> None:
    """Borrar un provider se lleva su credencial: viven en la misma entrada."""
    repo = _repo_with_providers(
        {"groq": {"type": "groq", "api_key": "gsk_secret"}},
    )
    uc = DeleteProviderUseCase(repo)
    uc.execute("groq")

    global_write = next(
        c[0][1] for c in repo.write_layer.call_args_list if c[0][0] == LayerName.GLOBAL
    )
    assert "groq" not in global_write["providers"]
    # La credencial no queda huérfana en ninguna parte del YAML escrito
    assert "gsk_secret" not in repr(global_write)


def test_does_not_touch_other_providers_credentials() -> None:
    """El borrado es quirúrgico: la api_key de los otros providers sobrevive."""
    repo = _repo_with_providers(
        {"groq": {"type": "groq", "api_key": "sk"}, "openai": {"api_key": "ok"}},
    )
    uc = DeleteProviderUseCase(repo)
    uc.execute("groq")

    global_write = next(
        c[0][1] for c in repo.write_layer.call_args_list if c[0][0] == LayerName.GLOBAL
    )
    assert "groq" not in global_write["providers"]
    assert global_write["providers"]["openai"]["api_key"] == "ok"


def test_only_writes_global_layer() -> None:
    """No hay capa de secrets que tocar: la única escritura es en global.yaml."""
    repo = _repo_with_providers({"groq": {"type": "groq", "api_key": "sk"}})
    uc = DeleteProviderUseCase(repo)
    uc.execute("groq")

    layers_written = [c[0][0] for c in repo.write_layer.call_args_list]
    assert layers_written == [LayerName.GLOBAL]


def test_nonexistent_provider_is_noop() -> None:
    """Si el provider no existe, no lanza error."""
    repo = _repo_with_providers({})
    uc = DeleteProviderUseCase(repo)
    uc.execute("no-existe")  # No debe lanzar excepción

    repo.write_layer.assert_called()
