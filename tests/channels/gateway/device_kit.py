"""Piezas comunes de los tests de dispositivos: uno conectado y lo que declara."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from inaki.channels.gateway.devices import AgentRef, AnnouncedDevice, DeviceHub, Requester
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.sessions import SqliteSessions
from inaki.channels.gateway.toolsets import AgentGrant, ToolDeclaration, Toolset, parse_declaration

FIXTURES = Path(__file__).parent / "fixtures"
DEV = AgentRef(id="dev", name="Dev")
OPS = AgentRef(id="ops", name="Ops")
LUIS = Requester(id="luis", name="Luis")


async def _current() -> bool:
    return True


def make_hub(tmp_path: Path) -> EventHub:
    return EventHub(SqliteSessions(tmp_path / "gateway.db"), retention_hours=72)


class Phone:
    """Un dispositivo con el flujo abierto."""

    def __init__(self, hub: EventHub, user_id: str, device_id: str) -> None:
        self.stream = hub.open_stream(user_id, None, _current, 30, device_id=device_id)

    async def next_event(self, timeout: float = 1.0) -> tuple[str, dict[str, Any]]:
        chunk = await asyncio.wait_for(self.stream.__anext__(), timeout)
        lines = dict(line.split(": ", 1) for line in chunk.strip().split("\n"))
        assert "id" not in lines  # transitorio
        return lines["event"], json.loads(lines["data"])

    async def next_call(self) -> dict[str, Any]:
        event, data = await self.next_event()
        assert event == "device.tool_call"
        return data

    async def nothing(self, timeout: float = 0.05) -> bool:
        try:
            await asyncio.wait_for(self.stream.__anext__(), timeout)
        except TimeoutError:
            return True
        return False


def declare(name: str, **changes: Any) -> ToolDeclaration:
    raw: dict[str, Any] = {
        "name": name,
        "description": f"Does {name}.",
        "parameters": {"type": "object", "properties": {}},
        "shareable": True,
    }
    return parse_declaration({**raw, **changes})


def fixture_tools(name: str) -> list[dict[str, Any]]:
    """Lo que declara hoy una app (``toolset_android`` o ``toolset_computer``)."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


def app_tools() -> list[dict[str, Any]]:
    """Lo que declaran hoy las dos apps, una vez cada tool: las que comparten tienen que ser
    iguales, o el agente vería una por dispositivo."""
    tools: dict[str, dict[str, Any]] = {}
    for raw in [*fixture_tools("toolset_android"), *fixture_tools("toolset_computer")]:
        assert tools.setdefault(raw["name"], raw) == raw
    return list(tools.values())


async def announce(
    central: DeviceHub,
    device_id: str,
    *tools: str | ToolDeclaration,
    user: str = "marta",
    name: str | None = None,
    shared: bool = False,
    agents: tuple[str, ...] = ("dev",),
) -> None:
    """El dispositivo declara ``tools`` y se las otorga todas a ``agents``."""
    declared = [declare(t) if isinstance(t, str) else t for t in tools]
    grant = AgentGrant(frozenset(t.name for t in declared), shared)
    await central.announce(
        AnnouncedDevice(
            device_id,
            user,
            name or f"Tel-{device_id}",
            Toolset("android", {t.name: t for t in declared}, {a: grant for a in agents}),
        )
    )
