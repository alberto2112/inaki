"""Tests para TelegramFileRecord (validación)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from inaki.channels.telegram.files.model import TelegramFileRecord


def _kwargs(**overrides):
    base = dict(
        agent_id="ag",
        channel="telegram",
        chat_id="-100",
        content_type="photo",
        file_id="F",
        file_unique_id="U",
        received_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )
    base.update(overrides)
    return base


def test_minimal_construction_ok():
    rec = TelegramFileRecord(**_kwargs())
    assert rec.media_group_id is None
    assert rec.caption is None
    assert rec.history_id is None


def test_naive_received_at_fails():
    with pytest.raises(ValidationError, match="UTC"):
        TelegramFileRecord(**_kwargs(received_at=datetime(2026, 5, 1)))


def test_empty_file_id_fails():
    with pytest.raises(ValidationError):
        TelegramFileRecord(**_kwargs(file_id=""))


def test_empty_chat_id_fails():
    with pytest.raises(ValidationError):
        TelegramFileRecord(**_kwargs(chat_id="   "))


def test_is_immutable():
    rec = TelegramFileRecord(**_kwargs())
    with pytest.raises((ValidationError, TypeError)):
        rec.file_id = "X"  # type: ignore[misc]


def test_invalid_content_type_fails():
    with pytest.raises(ValidationError):
        TelegramFileRecord(**_kwargs(content_type="raro"))
