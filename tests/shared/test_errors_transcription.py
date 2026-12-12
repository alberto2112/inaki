"""Tests de los errores de transcripción (tasks 1.1, 1.8).

Fija la jerarquía y los atributos:
- TranscriptionError es subclase de InakiError.
- TranscriptionFileTooLargeError lleva size_bytes y limit_bytes.
- UnknownTranscriptionProviderError es subclase de TranscriptionError.
"""

from __future__ import annotations

import pytest

from inaki.shared.errors import (
    InakiError,
    TranscriptionError,
    TranscriptionFileTooLargeError,
    UnknownTranscriptionProviderError,
)


def test_transcription_error_inherits_from_Inaki_error() -> None:
    err = TranscriptionError("boom")
    assert isinstance(err, InakiError)
    assert str(err) == "boom"


def test_file_too_large_inherits_transcription_error_and_saves_sizes() -> None:
    err = TranscriptionFileTooLargeError(size_bytes=30_000_000, limit_bytes=25_000_000)

    assert isinstance(err, TranscriptionError)
    assert err.size_bytes == 30_000_000
    assert err.limit_bytes == 25_000_000
    # El mensaje debe mencionar ambos tamaños para que sea útil en logs/Telegram.
    assert "30000000" in str(err) or "30_000_000" in str(err) or "30" in str(err)
    assert "25000000" in str(err) or "25_000_000" in str(err) or "25" in str(err)


def test_unknown_provider_error_inherits_transcription_error() -> None:
    err = UnknownTranscriptionProviderError("provider 'foo' no registrado")

    assert isinstance(err, TranscriptionError)
    assert isinstance(err, InakiError)
    assert "foo" in str(err)


def test_file_too_large_can_raise_and_catch_as_transcription_error() -> None:
    with pytest.raises(TranscriptionError) as exc_info:
        raise TranscriptionFileTooLargeError(size_bytes=1, limit_bytes=0)
    assert isinstance(exc_info.value, TranscriptionFileTooLargeError)
