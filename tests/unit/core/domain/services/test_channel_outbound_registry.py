"""Tests para ChannelOutboundRegistry."""

from __future__ import annotations

import pytest

from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.channel_port import IChannelOutbound

# ---------------------------------------------------------------------------
# Fake adapter para tests
# ---------------------------------------------------------------------------


class _FakeAdapter(IChannelOutbound):
    def __init__(self, name: str, kinds: set[OutboundKind]) -> None:
        self.channel_name = name
        self._kinds = kinds

    def capabilities(self) -> set[OutboundKind]:
        return self._kinds

    async def send(
        self,
        *,
        chat_id,
        kind,
        text=None,
        sources=None,
        caption=None,
        record_history=True,
        secret=False,
    ) -> None:
        pass  # pragma: no cover


def _text_adapter(name: str = "canal-a") -> _FakeAdapter:
    return _FakeAdapter(name, {OutboundKind.TEXT})


def _full_adapter(name: str = "canal-b") -> _FakeAdapter:
    return _FakeAdapter(name, {OutboundKind.TEXT, OutboundKind.PHOTO, OutboundKind.ALBUM})


# ---------------------------------------------------------------------------
# register + get
# ---------------------------------------------------------------------------


def test_register_and_get_returns_adapter():
    registry = ChannelOutboundRegistry()
    adapter = _text_adapter("telegram")
    registry.register(adapter)

    result = registry.get("telegram")

    assert result is adapter


def test_get_channel_unknown_raises_key_error():
    registry = ChannelOutboundRegistry()
    registry.register(_text_adapter("telegram"))

    with pytest.raises(KeyError, match="'slack'"):
        registry.get("slack")


def test_get_message_error_list_channels_available():
    registry = ChannelOutboundRegistry()
    registry.register(_text_adapter("telegram"))
    registry.register(_full_adapter("discord"))

    with pytest.raises(KeyError) as exc_info:
        registry.get("slack")

    # El mensaje debe mencionar los canales registrados
    message = str(exc_info.value)
    assert "discord" in message
    assert "telegram" in message


def test_get_without_adapters_registered_raises_key_error():
    registry = ChannelOutboundRegistry()

    with pytest.raises(KeyError, match="ninguno"):
        registry.get("cualquier-cosa")


# ---------------------------------------------------------------------------
# supports
# ---------------------------------------------------------------------------


def test_supports_returns_true_when_channel_and_kind_match():
    registry = ChannelOutboundRegistry()
    registry.register(_full_adapter("telegram"))

    assert registry.supports("telegram", OutboundKind.PHOTO) is True


def test_supports_returns_false_when_kind_no_supported():
    registry = ChannelOutboundRegistry()
    registry.register(_text_adapter("telegram"))  # solo TEXT

    assert registry.supports("telegram", OutboundKind.PHOTO) is False


def test_supports_returns_false_when_channel_no_registered():
    registry = ChannelOutboundRegistry()

    assert registry.supports("inexistente", OutboundKind.TEXT) is False


# ---------------------------------------------------------------------------
# list_channels
# ---------------------------------------------------------------------------


def test_list_channels_returns_list_empty_initial():
    registry = ChannelOutboundRegistry()

    assert registry.list_channels() == []


def test_list_channels_returns_channels_order_insertion():
    registry = ChannelOutboundRegistry()
    registry.register(_text_adapter("telegram"))
    registry.register(_full_adapter("discord"))

    channels = registry.list_channels()

    assert channels == ["telegram", "discord"]


# ---------------------------------------------------------------------------
# Sobreescritura con warning
# ---------------------------------------------------------------------------


def test_register_overwrites_adapter_existing(caplog):
    import logging

    registry = ChannelOutboundRegistry()
    adapter1 = _text_adapter("telegram")
    adapter2 = _full_adapter("telegram")

    with caplog.at_level(logging.WARNING):
        registry.register(adapter1)
        registry.register(adapter2)

    assert registry.get("telegram") is adapter2
    assert any("sobreescribiendo" in r.message for r in caplog.records)
