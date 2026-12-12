"""Tests de BufferingIntermediateSink."""

from __future__ import annotations

from inaki.kernel.ports.channel_port import BufferingIntermediateSink


async def test_buffering_sink_starts_empty():
    sink = BufferingIntermediateSink()
    assert sink.messages == []


async def test_buffering_sink_accumulates_in_order():
    sink = BufferingIntermediateSink()
    await sink.emit("uno")
    await sink.emit("dos")
    await sink.emit("tres")
    assert sink.messages == ["uno", "dos", "tres"]


async def test_buffering_sink_messages_returns_copy():
    """`messages` no debe permitir mutar el estado interno del sink."""
    sink = BufferingIntermediateSink()
    await sink.emit("a")
    snapshot = sink.messages
    snapshot.append("contaminación")
    assert sink.messages == ["a"]


# ---------------------------------------------------------------------------
# OutboundIntermediateSink — la vista "intermedio" del outbound
# ---------------------------------------------------------------------------


async def test_outbound_intermediate_sink_sends_text_without_history() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from inaki.kernel.domain.outbound_kind import OutboundKind
    from inaki.kernel.ports.channel_port import OutboundIntermediateSink

    outbound = MagicMock()
    outbound.send = AsyncMock()

    await OutboundIntermediateSink(outbound, "42").emit("voy a buscar...")

    outbound.send.assert_awaited_once_with(
        chat_id="42", kind=OutboundKind.TEXT, text="voy a buscar...", record_history=False
    )


async def test_outbound_intermediate_sink_swallows_transport_failures(caplog) -> None:
    import logging
    from unittest.mock import AsyncMock, MagicMock

    from inaki.kernel.ports.channel_port import OutboundIntermediateSink

    outbound = MagicMock()
    outbound.channel_name = "telegram"
    outbound.send = AsyncMock(side_effect=RuntimeError("red caída"))

    with caplog.at_level(logging.WARNING):
        await OutboundIntermediateSink(outbound, "42").emit("x")  # no lanza

    assert "Intermedio no entregado" in caplog.text
