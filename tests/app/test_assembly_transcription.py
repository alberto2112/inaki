"""Tests de la decisión de transcribir del ensamblador (``resolve_transcription``).

La decide el bloque ``transcription`` del agente (o el global que hereda), igual que
``photos.enabled`` o ``knowledge.enabled``; los canales no opinan:

- Sin bloque ``transcription`` → no se crea provider (``None``), sin error.
- Bloque con ``enabled: true`` → crea el provider, tenga o no canales.
- Bloque sin ``enabled`` (default ``false``) o con ``enabled: false`` → ``None``, sin error.

No se testea ``__init__`` completo (requiere IO real): se testea el helper aislado.
"""

from __future__ import annotations

from inaki.config import (
    AgentConfig,
    ChatHistoryConfig,
    EmbeddingConfig,
    LLMConfig,
    MemoriesConfig,
    ProviderConfig,
    TranscriptionConfig,
)
from inaki.perception.ports.transcription import ITranscriptionProvider
from inaki.app.assembly import resolve_transcription


def _default_providers() -> dict[str, ProviderConfig]:
    """Registry con creds para openrouter (llm) y groq (transcription)."""
    return {
        "openrouter": ProviderConfig(api_key="k"),
        "groq": ProviderConfig(api_key="k"),
    }


def _mk_cfg(
    *,
    channels: dict | None = None,
    transcription: TranscriptionConfig | None = None,
    providers: dict[str, ProviderConfig] | None = None,
) -> AgentConfig:
    return AgentConfig(
        id="test-agent",
        name="Test Agent",
        description="agente de test",
        system_prompt="prompt",
        llm=LLMConfig(provider="openrouter", model="m"),
        embedding=EmbeddingConfig(provider="e5_onnx", model_dirname="models/test"),
        memories=MemoriesConfig(db_filename=":memory:"),
        chat_history=ChatHistoryConfig(db_filename="/tmp/inaki_test/hist.db"),
        transcription=transcription,
        channels=channels or {},
        providers=providers if providers is not None else _default_providers(),
    )


def test_without_transcription_does_not_create_provider() -> None:
    assert resolve_transcription(_mk_cfg(channels={"telegram": {"token": "t"}})) is None


def test_transcription_active_creates_provider_without_import_channels() -> None:
    for channels in ({}, {"telegram": {"token": "t"}}):
        cfg = _mk_cfg(
            channels=channels,
            transcription=TranscriptionConfig(provider="groq", model="m", enabled=True),
        )
        assert isinstance(resolve_transcription(cfg), ITranscriptionProvider), channels


def test_enabled_is_false_by_default() -> None:
    assert TranscriptionConfig().enabled is False


def test_block_without_enabled_does_not_create_provider() -> None:
    cfg = _mk_cfg(transcription=TranscriptionConfig(provider="groq", model="m"))
    assert resolve_transcription(cfg) is None


def test_transcription_with_enabled_false_does_not_create_provider() -> None:
    cfg = _mk_cfg(
        channels={"telegram": {"token": "t"}},
        transcription=TranscriptionConfig(provider="groq", model="m", enabled=False),
    )
    assert resolve_transcription(cfg) is None


def test_channels_already_no_longer_accept_voice_enabled() -> None:
    """El interruptor se mudó a ``transcription.enabled``: en un canal es un typo."""
    from pydantic import ValidationError

    from inaki.channels.gateway.config import GatewayAgentConfig
    from inaki.channels.telegram.config import TelegramChannelConfig

    for model in (TelegramChannelConfig, GatewayAgentConfig):
        try:
            model.model_validate({"voice_enabled": False})
        except ValidationError:
            continue
        raise AssertionError(f"{model.__name__} todavía acepta voice_enabled")
