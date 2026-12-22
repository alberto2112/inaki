"""``ChannelRouter``: resolución por dueño, cascada de fallback y destinos del kernel."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.channel_router import (
    ChannelFallbackSettings,
    ChannelRouter,
    FileOutbound,
    NullOutbound,
    parse_target,
)
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.channel_port import IChannelOutbound, OutboundIntermediateSink


class FakeOutbound(IChannelOutbound):
    """Outbound de prueba: registra cada ``send`` en un ``AsyncMock``."""

    def __init__(self, name: str = "telegram") -> None:
        self.channel_name = name
        self.send_mock = AsyncMock()

    def capabilities(self) -> set[OutboundKind]:
        return set(OutboundKind)

    async def send(self, **kwargs) -> None:  # type: ignore[override]
        await self.send_mock(**kwargs)


def _registry(*outbounds: IChannelOutbound) -> ChannelOutboundRegistry:
    reg = ChannelOutboundRegistry()
    for o in outbounds:
        reg.register(o)
    return reg


def _router(registries: dict[str, ChannelOutboundRegistry], **kwargs) -> ChannelRouter:
    return ChannelRouter(resolve_outbounds=lambda aid: registries.get(aid or ""), **kwargs)


# ---------------------------------------------------------------------------
# parse_target
# ---------------------------------------------------------------------------


def test_parse_target_splits_channel_and_chat_id() -> None:
    assert parse_target("telegram:-100123") == ("telegram", "-100123")
    assert parse_target("file:///var/log/x.log") == ("file", "/var/log/x.log")
    assert parse_target("null:") == ("null", "")


def test_parse_target_without_prefix_is_error() -> None:
    with pytest.raises(ValueError):
        parse_target("sin-prefijo")


# ---------------------------------------------------------------------------
# Resolución por dueño
# ---------------------------------------------------------------------------


async def test_sends_outbound_agent_owner() -> None:
    tg_a, tg_b = FakeOutbound(), FakeOutbound()
    router = _router({"a": _registry(tg_a), "b": _registry(tg_b)})

    dr = await router.send_message("telegram:42", "hola", agent_id="a")

    tg_a.send_mock.assert_awaited_once_with(
        chat_id="42", kind=OutboundKind.TEXT, text="hola", record_history=True
    )
    tg_b.send_mock.assert_not_awaited()
    assert dr.original_target == dr.resolved_target == "telegram:42"


async def test_record_history_false_propagates_outbound() -> None:
    tg = FakeOutbound()
    router = _router({"a": _registry(tg)})

    await router.send_message("telegram:42", "hola", agent_id="a", record_history=False)

    assert tg.send_mock.await_args.kwargs["record_history"] is False  # type: ignore[union-attr]


async def test_secret_reaches_the_outbound() -> None:
    tg = FakeOutbound()
    router = _router({"a": _registry(tg)})

    await router.send_message("telegram:42", "tok", agent_id="a", secret=True)

    assert tg.send_mock.await_args.kwargs["secret"] is True  # type: ignore[union-attr]


async def test_secret_never_falls_back(tmp_path: Path) -> None:
    log = tmp_path / "out.log"
    router = _router({}, hardcoded_fallback=f"file://{log}")

    with pytest.raises(ValueError, match="secreto"):
        await router.send_message("telegram:42", "tok", agent_id="a", secret=True)

    assert not log.exists()


async def test_without_agent_never_persists_even_if_resolves() -> None:
    """Sin dueño el resolver puede devolver un registro (el del primer agente), pero
    el historial es de alguien: sin agente no se escribe en el de nadie."""
    tg = FakeOutbound()
    router = ChannelRouter(resolve_outbounds=lambda aid: _registry(tg))

    await router.send_message("telegram:42", "hola", agent_id=None)

    assert tg.send_mock.await_args.kwargs["record_history"] is False  # type: ignore[union-attr]


def test_is_conversational_depends_registry_agent() -> None:
    router = _router({"a": _registry(FakeOutbound())})

    assert router.is_conversational("telegram", "a") is True
    assert router.is_conversational("telegram", "b") is False
    assert router.is_conversational("cli", "a") is False


# ---------------------------------------------------------------------------
# Cascada de fallback
# ---------------------------------------------------------------------------


async def test_channel_without_outbound_falls_override_channel(tmp_path: Path) -> None:
    target = tmp_path / "cli.log"
    router = _router({}, fallback=ChannelFallbackSettings(overrides={"cli": f"file://{target}"}))

    dr = await router.send_message("cli:local", "texto", agent_id="a")

    assert dr.original_target == "cli:local"
    assert dr.resolved_target == f"file://{target}"
    assert "texto" in target.read_text()


async def test_override_wins_default_and_default_hardcoded() -> None:
    cfg = ChannelFallbackSettings(default="null:default", overrides={"cli": "null:override"})
    router = _router({}, fallback=cfg, hardcoded_fallback="null:hardcoded")

    assert (await router.send_message("cli:x", "t")).resolved_target == "null:override"
    assert (await router.send_message("rest:x", "t")).resolved_target == "null:default"


async def test_without_config_falls_hardcoded(tmp_path: Path) -> None:
    target = tmp_path / "hardcoded.log"
    router = _router({}, hardcoded_fallback=f"file://{target}")

    dr = await router.send_message("daemon:x", "linea")

    assert dr.resolved_target == f"file://{target}"
    assert target.read_text().endswith("| linea\n")


async def test_fallback_can_be_channel_agent() -> None:
    tg = FakeOutbound()
    router = _router(
        {"a": _registry(tg)}, fallback=ChannelFallbackSettings(overrides={"cli": "telegram:7"})
    )

    dr = await router.send_message("cli:local", "t", agent_id="a")

    assert dr.resolved_target == "telegram:7"
    tg.send_mock.assert_awaited_once()


async def test_nothing_resolves_is_error_explicit() -> None:
    router = _router({}, hardcoded_fallback="slack:nadie")

    with pytest.raises(ValueError, match="Ningún destino resuelve"):
        await router.send_message("cli:x", "t")


def test_build_intermediate_sink_uses_same_cascade() -> None:
    tg = FakeOutbound()
    router = _router({"a": _registry(tg)})

    sink = router.build_intermediate_sink("telegram:9", agent_id="a")

    assert isinstance(sink, OutboundIntermediateSink)
    assert sink._outbound is tg and sink._chat_id == "9"


# ---------------------------------------------------------------------------
# Destinos del kernel
# ---------------------------------------------------------------------------


async def test_file_outbound_appends_with_marker_time(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "out.log"
    out = FileOutbound()

    await out.send(chat_id=str(target), kind=OutboundKind.TEXT, text="uno")
    await out.send(chat_id=str(target), kind=OutboundKind.TEXT, text="dos")

    lines = target.read_text().splitlines()
    assert [line.split(" | ", 1)[1] for line in lines] == ["uno", "dos"]
    assert all("T" in line.split(" | ")[0] for line in lines)


async def test_file_outbound_only_text(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        await FileOutbound().send(chat_id=str(tmp_path / "x"), kind=OutboundKind.PHOTO)


async def test_null_outbound_discards_without_fail() -> None:
    await NullOutbound().send(chat_id="", kind=OutboundKind.TEXT, text="nada")
    assert NullOutbound().capabilities() == {OutboundKind.TEXT}


# ---------------------------------------------------------------------------
# history_scope
# ---------------------------------------------------------------------------


class ScopedOutbound(FakeOutbound):
    """An outbound whose addresses differ from its history scope (like the gateway)."""

    async def history_chat_id(self, chat_id: str) -> str:
        return chat_id.rpartition("/")[2]


async def test_history_scope_asks_the_channel_for_its_chat_id() -> None:
    router = _router({"dev": _registry(ScopedOutbound("gateway"))})

    assert await router.history_scope("gateway:marta/s1", agent_id="dev") == ("gateway", "s1")


async def test_history_scope_defaults_to_the_target_chat_id() -> None:
    router = _router({"dev": _registry(FakeOutbound("telegram"))})

    assert await router.history_scope("telegram:-100123", agent_id="dev") == (
        "telegram",
        "-100123",
    )


async def test_history_scope_without_outbound_keeps_the_target() -> None:
    """A target that falls to the fallback keeps its own scope, as before."""
    router = _router({})

    assert await router.history_scope("gateway:marta/s1", agent_id="dev") == (
        "gateway",
        "marta/s1",
    )
