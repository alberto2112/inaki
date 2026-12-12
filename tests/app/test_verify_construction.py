"""``verify_construction``: lo que ``config_set`` exige de los adapters antes de aceptar.

El composition root la arma con ``verify()`` de las factories de LLM y embedding (la
primera mitad de ``create``): resuelve adapter y credenciales de CADA agente —el LLM
del agente, el LLM de memoria si es distinto y el embedding— sin instanciar nada.
"""

from __future__ import annotations

import pytest

from inaki.app.assembly import verify_construction
from inaki.config import EmbeddingConfig, LLMConfig, ProviderConfig
from inaki.config.schema.memories import MemoryLLMConfig
from inaki.embedding.wiring import EmbeddingProviderFactory
from inaki.llm.wiring import LLMProviderFactory
from inaki.shared.errors import ConfigError
from tests.app.conftest import agent_cfg, global_cfg


@pytest.fixture(autouse=True)
def nothing_instantiated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verificar NO es construir: si algo llama a ``create`` el test explota."""

    def _no(*_a, **_k):
        raise AssertionError("verificar_construccion no puede instanciar un provider")

    monkeypatch.setattr(LLMProviderFactory, "create", _no)
    monkeypatch.setattr(EmbeddingProviderFactory, "create", _no)


def test_config_healthy_passes_without_instantiate_nothing() -> None:
    verify_construction(global_cfg(), [agent_cfg("a"), agent_cfg("b")])


def test_llm_with_provider_nonexistent_rejected() -> None:
    broken = agent_cfg("a")
    broken.llm = LLMConfig(provider="no-existe", model="m")

    with pytest.raises(ConfigError, match="no-existe"):
        verify_construction(global_cfg(), [agent_cfg("sano"), broken])


def test_credential_missing_rejected() -> None:
    no_key = agent_cfg("a")
    no_key.providers = {}  # openrouter exige api_key y ya no hay entrada

    with pytest.raises(ConfigError, match="openrouter"):
        verify_construction(global_cfg(), [no_key])


def test_embedding_with_nonexistent_provider_is_rejected() -> None:
    broken = agent_cfg("a")
    broken.embedding = EmbeddingConfig(provider="no-existe", model_dirname="models/test")

    with pytest.raises(ConfigError, match="no-existe"):
        verify_construction(global_cfg(), [broken])


def test_llm_memory_different_also_verified() -> None:
    with_memory = agent_cfg("a")
    with_memory.memories.llm = MemoryLLMConfig(provider="memoria-inexistente")

    with pytest.raises(ConfigError, match="memoria-inexistente"):
        verify_construction(global_cfg(), [with_memory])


def test_memory_llm_with_credential_in_providers_passes() -> None:
    other = agent_cfg("a")
    other.providers = {
        "openrouter": ProviderConfig(api_key="k1"),
        "groq": ProviderConfig(api_key="k2"),
    }
    other.memories.llm = MemoryLLMConfig(provider="groq", model="llama")

    verify_construction(global_cfg(), [other])
