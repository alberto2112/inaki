"""Tests de TranscriptionProviderFactory (task 1.6).

Contrato idéntico a LLMProviderFactory y EmbeddingProviderFactory:
- Auto-discovery: escanea inaki.perception.adapters.transcription por PROVIDER_NAME.
- create(cfg) retorna la instancia correspondiente al provider configurado.
- Error claro cuando el provider no está registrado.
- El test usa monkeypatch sobre el registry para evitar depender del estado real.
"""

from __future__ import annotations

import pytest

from inaki.config import ProviderConfig, TranscriptionConfig
from inaki.perception.adapters.transcription.base import (
    BaseTranscriptionProvider,
    ResolvedTranscriptionConfig,
)
from inaki.shared.errors import ConfigError, UnknownTranscriptionProviderError
from inaki.perception.wiring import TranscriptionProviderFactory


class _FakeProvider(BaseTranscriptionProvider):
    """Provider fake para aislar la factory del estado real del registry."""

    REQUIRES_CREDENTIALS = True

    def __init__(self, cfg: ResolvedTranscriptionConfig) -> None:
        self.cfg = cfg

    async def transcribe(self, audio: bytes, mime: str, language: str | None = None) -> str:
        return "fake"


@pytest.fixture(autouse=True)
def _reset_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Aísla cada test: registry vacío al entrar, restaurado al salir."""
    monkeypatch.setattr(TranscriptionProviderFactory, "_registry", {})


def test_create_returns_registered_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulamos que el auto-discovery ya cargó el registry con un fake.
    monkeypatch.setattr(
        TranscriptionProviderFactory,
        "_registry",
        {"fake": _FakeProvider},
    )
    # Patcheamos _load para que sea no-op y no pise nuestro registry de test.
    monkeypatch.setattr(TranscriptionProviderFactory, "_load", classmethod(lambda cls: None))

    cfg = TranscriptionConfig(provider="fake", model="m")
    providers = {"fake": ProviderConfig(api_key="K")}
    provider = TranscriptionProviderFactory.create(cfg, providers)

    assert isinstance(provider, _FakeProvider)
    assert provider.cfg.provider == "fake"
    assert provider.cfg.api_key == "K"


def test_create_raises_unknown_provider_if_not_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        TranscriptionProviderFactory,
        "_registry",
        {"groq": _FakeProvider},
    )
    monkeypatch.setattr(TranscriptionProviderFactory, "_load", classmethod(lambda cls: None))

    cfg = TranscriptionConfig(provider="inexistente", model="m")
    with pytest.raises(UnknownTranscriptionProviderError) as exc_info:
        TranscriptionProviderFactory.create(cfg, providers={})

    assert "inexistente" in str(exc_info.value)
    # También debe mencionar los disponibles para debug.
    assert "groq" in str(exc_info.value)


def test_create_without_entry_and_adapter_requires_creds_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REQUIRES_CREDENTIALS=True y sin entrada en providers → ConfigError."""
    monkeypatch.setattr(
        TranscriptionProviderFactory,
        "_registry",
        {"fake": _FakeProvider},
    )
    monkeypatch.setattr(TranscriptionProviderFactory, "_load", classmethod(lambda cls: None))

    cfg = TranscriptionConfig(provider="fake", model="m")
    with pytest.raises(ConfigError) as exc_info:
        TranscriptionProviderFactory.create(cfg, providers={})

    assert "fake" in str(exc_info.value)
