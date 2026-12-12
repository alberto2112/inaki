"""Tests del port ITranscriptionProvider (task 1.2).

Contrato estructural:
- Es una ABC (no se puede instanciar sin implementar transcribe()).
- transcribe es abstracto y async, con la firma acordada en el spec.
- Una implementación concreta puede instanciarse y retorna str.
"""

from __future__ import annotations

import inspect

import pytest

from inaki.perception.ports.transcription import ITranscriptionProvider


def test_port_is_abc_and_cannot_be_instantiated_directly() -> None:
    with pytest.raises(TypeError):
        ITranscriptionProvider()  # type: ignore[abstract]


def test_transcribe_is_async_and_abstract() -> None:
    assert getattr(ITranscriptionProvider.transcribe, "__isabstractmethod__", False) is True
    assert inspect.iscoroutinefunction(ITranscriptionProvider.transcribe)


def test_transcribe_exposes_spec_signature() -> None:
    sig = inspect.signature(ITranscriptionProvider.transcribe)
    params = list(sig.parameters.keys())
    # self + audio + mime + language
    assert params == ["self", "audio", "mime", "language"]


async def test_concrete_subclass_can_be_instantiated_and_returns_str() -> None:
    class _Dummy(ITranscriptionProvider):
        async def transcribe(self, audio: bytes, mime: str, language: str | None = None) -> str:
            return "texto"

    provider = _Dummy()
    result = await provider.transcribe(b"abc", "audio/ogg", None)
    assert result == "texto"
