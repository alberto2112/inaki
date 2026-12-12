"""Tests del wiring del LLM de memoria (`inaki.memory.wiring`).

Cubre `inaki.memory.wiring.resolve_memories_llm`, que decide si
los jobs de memoria reutilizan el LLM del agente o instancian uno dedicado según
`cfg.memories.llm`. Los tests son aislados: no corren `__init__` completo
(requiere IO real). Mismo patrón que `test_container_transcription.py`.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from inaki.config import (
    AgentConfig,
    ChatHistoryConfig,
    EmbeddingConfig,
    LLMConfig,
    MemoriesConfig,
    MemoryLLMConfig,
    ProviderConfig,
)
from inaki.memory.wiring import resolve_memories_llm
from inaki.llm.wiring import LLMProviderFactory


def _mk_cfg(
    *,
    memory_llm: MemoryLLMConfig | None = None,
    base_model: str = "openai/gpt-oss-120b",
    base_provider: str = "groq",
    providers: dict[str, ProviderConfig] | None = None,
) -> AgentConfig:
    if providers is None:
        providers = {"groq": ProviderConfig(api_key="KEY_BASE")}
    return AgentConfig(
        id="test-agent",
        name="Test Agent",
        description="agente de test",
        system_prompt="prompt",
        llm=LLMConfig(
            provider=base_provider,
            model=base_model,
            temperature=0.7,
            max_tokens=2048,
            reasoning_effort="high",
        ),
        embedding=EmbeddingConfig(provider="e5_onnx", model_dirname="models/test"),
        memories=MemoriesConfig(db_filename=":memory:", llm=memory_llm),
        chat_history=ChatHistoryConfig(db_filename="/tmp/inaki_test/hist.db"),
        providers=providers,
    )


def test_resolve_memories_llm_without_override_reuses_base_instance() -> None:
    cfg = _mk_cfg(memory_llm=None)
    base_llm = MagicMock()

    result = resolve_memories_llm(cfg, base_llm)

    assert result is base_llm


def test_resolve_memories_llm_override_matching_base_reuses() -> None:
    """
    Si el override existe pero resuelve a una config (sin creds) idéntica al
    base, se reusa la instancia base.

    Tras el refactor a providers top-level, el override ya NO lleva ``api_key``;
    la comparación es sobre los campos de feature (provider, model, temperature,
    max_tokens, reasoning_effort).
    """
    cfg = _mk_cfg(
        memory_llm=MemoryLLMConfig(
            provider="groq",
            model="openai/gpt-oss-120b",
            temperature=0.7,
            max_tokens=2048,
            reasoning_effort="high",
        ),
    )
    base_llm = MagicMock()

    result = resolve_memories_llm(cfg, base_llm)

    assert result is base_llm


def test_resolve_memories_llm_different_override_new_provider_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _mk_cfg(
        memory_llm=MemoryLLMConfig(
            model="llama-3.3-70b-versatile",
            reasoning_effort=None,
            max_tokens=8192,
        ),
    )
    base_llm = MagicMock(name="base_llm")
    dedicated_instance = MagicMock(name="dedicada")

    factory_calls: list[tuple[LLMConfig, dict[str, ProviderConfig]]] = []

    def fake_create(cls, llm_cfg: LLMConfig, providers: dict[str, ProviderConfig]):
        factory_calls.append((llm_cfg, providers))
        return dedicated_instance

    monkeypatch.setattr(LLMProviderFactory, "create", classmethod(fake_create))

    result = resolve_memories_llm(cfg, base_llm)

    assert result is dedicated_instance
    assert result is not base_llm
    # La factory recibió la LLMConfig ya mergeada (override aplicado) y el
    # registry entero: las creds y el ``type`` los resuelve ella, igual que
    # para el LLM del agente.
    assert len(factory_calls) == 1
    effective, providers = factory_calls[0]
    assert effective.model == "llama-3.3-70b-versatile"
    assert effective.reasoning_effort is None
    assert effective.max_tokens == 8192
    assert effective.provider == "groq"  # heredado
    assert providers is cfg.providers


def test_resolve_memories_llm_propagates_validation_config_error() -> None:
    """
    Si el override cambia a un provider que requiere creds y no hay entry en
    el registry, la factory (``create``) levanta ``ConfigError``
    al instanciar el adapter.
    """
    from inaki.shared.errors import ConfigError

    cfg = _mk_cfg(
        memory_llm=MemoryLLMConfig(provider="openai", model="gpt-4o-mini"),
    )
    base_llm = MagicMock()

    with pytest.raises(ConfigError):
        resolve_memories_llm(cfg, base_llm)


def test_resolve_memories_llm_respects_registry_entry_type() -> None:
    """Una entrada con ``type`` explícito (``groq-work: {type: groq}``) sirve
    para ``memories.llm`` igual que para ``llm``: la key elige las credenciales
    y el ``type`` elige el adapter. Regresión: el camino de memoria resolvía el
    adapter por la KEY y abortaba con "Proveedor LLM 'groq-work' no encontrado"."""
    from inaki.llm.groq import GroqProvider

    cfg = _mk_cfg(
        memory_llm=MemoryLLMConfig(provider="groq-work", model="llama-3.3-70b-versatile"),
        providers={
            "groq": ProviderConfig(api_key="KEY_BASE"),
            "groq-work": ProviderConfig(type="groq", api_key="KEY_WORK"),
        },
    )

    result = resolve_memories_llm(cfg, MagicMock(name="base_llm"))

    assert isinstance(result, GroqProvider)
    assert result._cfg.api_key == "KEY_WORK"
    assert result._cfg.model == "llama-3.3-70b-versatile"
