"""Qué dispositivos usa un turno: el que escribió y los elegidos en ese chat."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.sessions import SqliteSessions
from inaki.channels.gateway.turn_devices import (
    ChatDevices,
    DevicesInUse,
    SqliteChatDevices,
    TurnDevices,
    use_in_ephemeral_chat,
)
from inaki.shared.channel_context import TurnScope
from tests.channels.gateway.device_kit import Phone


@pytest.fixture
async def chat(tmp_path: Path) -> tuple[SqliteChatDevices, TurnDevices, EventHub, str]:
    sessions = SqliteSessions(tmp_path / "gateway.db")
    hub = EventHub(sessions, retention_hours=72)
    session = await sessions.create("marta", "dev", "persistente", None, datetime.now(UTC))
    chats = SqliteChatDevices(sessions)
    return chats, TurnDevices(chats, hub), hub, session.session_id


Chat = tuple[SqliteChatDevices, TurnDevices, EventHub, str]


async def test_the_one_that_wrote_plus_the_chosen_ones(chat: Chat) -> None:
    chats, devices, hub, session_id = chat
    _all = [Phone(hub, "marta", d) for d in ("movil", "mac", "tablet")]
    _other = Phone(hub, "luis", "de-luis")
    scope = TurnScope("gateway", session_id)

    # Nadie escribió todavía ni se eligió nada: todos los conectados.
    assert await devices.in_use(scope, "marta") == DevicesInUse(("tablet", "mac", "movil"))

    await chats.wrote(session_id, "mac")
    assert await devices.in_use(scope, "marta") == DevicesInUse(("mac",), "mac")

    await chats.choose(session_id, ["movil", "movil", "de-luis", "apagado"])
    # El de otro va aparte: quién puede usarlo lo decide la fuente de tools.
    assert await devices.in_use(scope, "marta") == DevicesInUse(
        ("mac", "movil"), "mac", ("de-luis",)
    )
    assert (await chats.get(session_id)).chosen == ("movil", "de-luis", "apagado")

    await chats.wrote(session_id, "movil")
    assert await devices.in_use(scope, "marta") == DevicesInUse(("movil",), "movil", ("de-luis",))


async def test_the_device_of_another_user_needs_none_of_ones_own(chat: Chat) -> None:
    """Un recordatorio que vuelve al chat con las apps del usuario cerradas."""
    chats, devices, hub, session_id = chat
    _other = Phone(hub, "luis", "de-luis")
    await chats.wrote(session_id, "apagado")
    await chats.choose(session_id, ["de-luis"])

    assert await devices.in_use(TurnScope("gateway", session_id), "marta") == DevicesInUse(
        foreign=("de-luis",)
    )
    # En otro canal no hay elección, y sin elegirlo no cuenta.
    assert await devices.in_use(TurnScope("telegram", session_id), "marta") == DevicesInUse()
    await chats.choose(session_id, [])
    assert await devices.in_use(TurnScope("gateway", session_id), "marta") == DevicesInUse()


async def test_if_the_one_that_wrote_is_gone_only_the_chosen_ones_are_left(chat: Chat) -> None:
    chats, devices, hub, session_id = chat
    _movil, _mac = Phone(hub, "marta", "movil"), Phone(hub, "marta", "mac")
    await chats.wrote(session_id, "apagado")
    scope = TurnScope("gateway", session_id)

    assert await devices.in_use(scope, "marta") == DevicesInUse()
    await chats.choose(session_id, ["movil"])
    assert await devices.in_use(scope, "marta") == DevicesInUse(("movil",))


async def test_any_other_channel_uses_every_connected_device(chat: Chat) -> None:
    chats, devices, hub, session_id = chat
    _all = [Phone(hub, "marta", d) for d in ("a", "b")]
    await chats.wrote(session_id, "a")

    in_use = await devices.in_use(TurnScope("telegram", session_id), "marta")

    assert in_use == DevicesInUse(("b", "a"))


async def test_an_ephemeral_chat_brings_its_own_and_only_in_its_task(chat: Chat) -> None:
    _, devices, hub, _ = chat
    _all = [Phone(hub, "marta", d) for d in ("a", "b", "c")]
    barrier = asyncio.Barrier(2)

    async def turn(chat_id: str, chosen: ChatDevices) -> DevicesInUse:
        use_in_ephemeral_chat(chat_id, chosen)
        await barrier.wait()
        return await devices.in_use(TurnScope("gateway", chat_id), "marta")

    one, two = await asyncio.gather(
        turn("eph:1", ChatDevices("a")), turn("eph:2", ChatDevices("b", ("c",)))
    )

    assert one == DevicesInUse(("a",), "a")
    assert two == DevicesInUse(("b", "c"), "b")


async def test_a_deleted_session_leaves_nothing_behind(chat: Chat) -> None:
    chats, _, _, session_id = chat
    await chats.wrote(session_id, "a")
    await chats.choose(session_id, ["b"])
    sessions = chats._sessions

    assert await sessions.delete("luis", session_id) is False
    assert await chats.get(session_id) == ChatDevices("a", ("b",))
    assert await sessions.delete("marta", session_id) is True
    assert await chats.get(session_id) == ChatDevices()
    await chats.wrote(session_id, "a")  # un mensaje que se cruzó con el borrado
    assert await chats.get(session_id) == ChatDevices()
