"""Tools de dispositivo por agente (feature ``per-agent-device-tools`` de la app, S3-S8).

El teléfono otorga cada tool a UN agente (``PUT /v1/device/agent-tools``); el servidor solo
llama al teléfono para el agente al que se la otorgó, en cualquier canal, y las claves del
contrato van en inglés.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.device_tools import GetLocationTool, NotifyTool, build_device_tools
from inaki.channels.gateway.devices import (
    ERROR_NOT_GRANTED,
    ERROR_NOT_SHARED,
    ERROR_UNAVAILABLE,
    AgentGrant,
    AgentRef,
    DeviceHub,
    DeviceResponse,
    Requester,
)
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.sessions import SqliteSessions
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.domain.identity import ResolvedUser, UserRole
from inaki.shared.channel_context import TurnScope
from inaki.shared.identity import USER_CHANNEL, IdentityScope
from tests.channels.gateway.conftest import fake_agent, link_async
from tests.conftest import FakeIdentityGate

MARTA = ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)
PEPE = ResolvedUser(user_id="pepe", name="Pepe", role=UserRole.GUEST, agents=("dev",))
DEV = AgentRef(id="dev", name="Dev")
OPS = AgentRef(id="ops", name="Ops")
LUIS = Requester(id="luis", name="Luis")


async def _current() -> bool:
    return True


def _hub(tmp_path: Path) -> EventHub:
    return EventHub(SqliteSessions(tmp_path / "gateway.db"), retention_hours=72)


class Phone:
    def __init__(self, hub: EventHub, user_id: str, device_id: str) -> None:
        self.stream = hub.open_stream(user_id, None, _current, 30, device_id=device_id)

    async def next_call(self, timeout: float = 1.0) -> dict[str, Any]:
        chunk = await asyncio.wait_for(self.stream.__anext__(), timeout)
        lines = dict(line.split(": ", 1) for line in chunk.strip().split("\n"))
        assert lines["event"] == "device.tool_call"
        return dict(json.loads(lines["data"]))

    async def nothing(self, timeout: float = 0.05) -> bool:
        try:
            await asyncio.wait_for(self.stream.__anext__(), timeout)
        except TimeoutError:
            return True
        return False


def _grant(
    central: DeviceHub, device_id: str, agent_id: str, tools: list[str], shared: bool = False
) -> None:
    central.announce(device_id, {agent_id: AgentGrant(frozenset(tools), shared)})


@pytest.fixture
async def http(
    tmp_path: Path,
) -> AsyncIterator[tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]]]:
    store = SqliteDevices(tmp_path / "gateway.db")
    await store.ensure_schema()
    gate = FakeIdentityGate()
    app = create_app(
        store=store,
        identity_gate=gate,
        agents={"dev": fake_agent("dev"), "ops": fake_agent("ops")},
        rate_limit_per_minute=1000,
    )
    await app.state.sessions.ensure_schema()
    headers = {
        "a": await link_async(store, gate, MARTA, "a", "tok-a"),
        "b": await link_async(store, gate, MARTA, "b", "tok-b"),
        "pepe": await link_async(store, gate, PEPE, "p", "tok-p"),
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://t") as client:
        yield client, app, headers


# --- S3: anuncio por agente -------------------------------------------------------------


async def test_agent_tools_accepts_per_agent_and_reports_what_it_ignored(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    client, app, h = http
    body = {
        "agents": {
            "dev": {"tools": ["send_sms", "notify", "teleport"], "shared_with_operators": True},
            "ops": {"tools": ["get_location"]},
            "ghost": {"tools": ["notify"]},
            "empty": {"tools": []},
        }
    }

    r = await client.put("/v1/device/agent-tools", json=body, headers=h["a"])

    assert r.status_code == 200
    assert r.json() == {
        "agents": {
            "dev": {"tools": ["notify", "send_sms"], "shared_with_operators": True},
            "ops": {"tools": ["get_location"], "shared_with_operators": False},
        },
        "ignored": {"agents": ["empty", "ghost"], "tools": {"dev": ["teleport"]}},
    }
    central: DeviceHub = app.state.devices
    assert central.granted("a", "dev") == {"notify", "send_sms"}
    assert central.granted("a", "ops") == {"get_location"}
    assert (central.shared("a", "dev"), central.shared("a", "ops")) == (True, False)
    assert central.granted("b", "dev") == frozenset()


async def test_agent_tools_ignores_agents_the_user_may_not_use(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    client, app, h = http
    body = {"agents": {"dev": {"tools": ["notify"]}, "ops": {"tools": ["notify"]}}}

    r = await client.put("/v1/device/agent-tools", json=body, headers=h["pepe"])

    assert r.json() == {
        "agents": {"dev": {"tools": ["notify"], "shared_with_operators": False}},
        "ignored": {"agents": ["ops"], "tools": {}},
    }
    assert app.state.devices.granted("p", "ops") == frozenset()


async def test_agent_tools_is_a_snapshot_that_replaces_every_grant(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    client, app, h = http
    first = {"agents": {"dev": {"tools": ["notify"], "shared_with_operators": True}}}
    await client.put("/v1/device/agent-tools", json=first, headers=h["a"])

    second = {"agents": {"ops": {"tools": ["get_location"]}}}
    await client.put("/v1/device/agent-tools", json=second, headers=h["a"])

    central: DeviceHub = app.state.devices
    assert central.granted("a", "dev") == frozenset()
    assert central.shared("a", "dev") is False
    assert central.granted("a", "ops") == {"get_location"}


@pytest.mark.parametrize(
    "body",
    [
        {"agents": {"dev": {"tools": ["notify"], "sms_silent": True}}},
        {"agents": {"dev": {"tools": ["notify"]}}, "extra": 1},
        {"agents": {"dev": {"tools": ["notify"], "sms_contacts_only": True}}},
        {"tools": ["notify"]},
        {"agents": {"dev": {"tools": ["notify"] * 51}}},
    ],
)
async def test_agent_tools_rejects_unknown_fields_at_every_level(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]], body: dict[str, Any]
) -> None:
    client, app, h = http

    r = await client.put("/v1/device/agent-tools", json=body, headers=h["a"])

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert app.state.devices.granted("a", "dev") == frozenset()


async def test_device_routes_require_bearer(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    client, _, _ = http

    r1 = await client.put("/v1/device/agent-tools", json={"agents": {}})
    r2 = await client.put("/v1/device/tools", json={"tools": []})
    r3 = await client.post("/v1/device/tool-calls/x", json={"status": "ok", "result": {}})

    assert (r1.status_code, r2.status_code, r3.status_code) == (401, 401, 401)


# --- S4: el anuncio plano se rechaza --------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"tools": ["notify"], "shared_with_operators": True},
        {"tools": []},
        {"whatever": 1},
    ],
)
async def test_legacy_announce_is_410_and_clears_that_device(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]], body: dict[str, Any]
) -> None:
    client, app, h = http
    grants = {"agents": {"dev": {"tools": ["notify"], "shared_with_operators": True}}}
    await client.put("/v1/device/agent-tools", json=grants, headers=h["a"])
    await client.put("/v1/device/agent-tools", json=grants, headers=h["b"])

    r = await client.put("/v1/device/tools", json=body, headers=h["a"])

    assert r.status_code == 410
    assert set(r.json()) == {"error", "detalle"}
    assert "agent-tools" in r.json()["detalle"]
    central: DeviceHub = app.state.devices
    assert central.granted("a", "dev") == frozenset()
    assert central.shared("a", "dev") is False
    assert central.granted("b", "dev") == {"notify"}


# --- S5: claves en inglés -------------------------------------------------------------------


async def test_tool_call_event_carries_the_agent_and_english_keys(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    _grant(central, "a", "dev", ["notify"], shared=True)
    phone = Phone(hub, "marta", "a")

    own = asyncio.create_task(central.call_device("marta", DEV, "notify", {"title": "t"}))
    call = await phone.next_call()
    central.resolver("a", call["call_id"], DeviceResponse(True, {"shown": True}))
    await own
    asked = asyncio.create_task(
        central.call_device("marta", DEV, "notify", {"title": "t"}, requester=LUIS)
    )
    call_for_operator = await phone.next_call()
    central.resolver("a", call_for_operator["call_id"], DeviceResponse(True, {"shown": True}))
    await asked

    assert set(call) == {"call_id", "tool", "args", "agent", "expires_at"}
    assert call["agent"] == {"id": "dev", "name": "Dev"}
    assert call["expires_at"].endswith("Z")
    assert set(call_for_operator) == {
        "call_id",
        "tool",
        "args",
        "agent",
        "requested_by",
        "expires_at",
    }
    assert call_for_operator["requested_by"] == {"id": "luis", "name": "Luis"}


async def test_answer_takes_english_keys(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    client, app, h = http
    central: DeviceHub = app.state.devices
    _grant(central, "a", "dev", ["send_sms", "notify"])
    phone = Phone(app.state.hub, "marta", "a")

    ok_task = asyncio.create_task(central.call_device("marta", DEV, "notify", {}))
    ok_id = (await phone.next_call())["call_id"]
    ok = await client.post(
        f"/v1/device/tool-calls/{ok_id}",
        json={"status": "ok", "result": {"shown": True}},
        headers=h["a"],
    )
    error_task = asyncio.create_task(central.call_device("marta", DEV, "send_sms", {}))
    error_id = (await phone.next_call())["call_id"]
    error = await client.post(
        f"/v1/device/tool-calls/{error_id}",
        json={"status": "error", "error": "rejected_by_user", "detail": "no"},
        headers=h["a"],
    )

    assert (ok.status_code, error.status_code) == (204, 204)
    assert await ok_task == DeviceResponse(ok=True, result={"shown": True})
    assert await error_task == DeviceResponse.failure("rejected_by_user", "no")


@pytest.mark.parametrize(
    "body",
    [
        {"estado": "ok", "resultado": {}},
        {"status": "error", "error": "x", "detalle": "y"},
        {"status": "ok"},
        {"status": "error"},
        {"status": "maybe", "result": {}},
    ],
)
async def test_answer_with_spanish_or_inconsistent_keys_is_422(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]], body: dict[str, Any]
) -> None:
    client, _, h = http

    r = await client.post("/v1/device/tool-calls/x", json=body, headers=h["a"])

    assert r.status_code == 422


# --- S6 (ejecución) y S7: solo el agente al que se otorgó -------------------------------------


async def test_call_only_reaches_a_device_that_granted_the_tool_to_that_agent(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    _grant(central, "a", "ops", ["notify"])  # la tool, pero para OTRO agente
    phone = Phone(hub, "marta", "a")

    response = await central.call_device("marta", DEV, "notify", {})

    assert (response.ok, response.error) == (False, ERROR_NOT_GRANTED)
    assert "app" in (response.detail or "")
    assert await phone.nothing()


async def test_without_connected_device_it_is_still_device_unavailable(tmp_path: Path) -> None:
    central = DeviceHub(_hub(tmp_path))
    _grant(central, "a", "dev", ["notify"])  # otorgada pero sin flujo abierto

    response = await central.call_device("marta", DEV, "notify", {})

    assert response.error == ERROR_UNAVAILABLE


async def test_target_skips_a_newer_device_that_did_not_grant_that_agent(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    _grant(central, "old", "dev", ["notify"])
    _grant(central, "new", "ops", ["notify"])
    old = Phone(hub, "marta", "old")
    new = Phone(hub, "marta", "new")  # más reciente, pero no para ``dev``

    task = asyncio.create_task(central.call_device("marta", DEV, "notify", {}))
    call = await old.next_call()
    central.resolver("old", call["call_id"], DeviceResponse(True, {"shown": True}))

    assert (await task).ok
    assert await new.nothing()


class RecordingCentral:
    def __init__(self, response: DeviceResponse) -> None:
        self.response = response
        self.calls: list[tuple[str, AgentRef, str]] = []

    async def call_device(
        self,
        user_id: str,
        agent: AgentRef,
        tool: str,
        args: dict[str, Any],
        *,
        requester: Requester | None = None,
    ) -> DeviceResponse:
        self.calls.append((user_id, agent, tool))
        return self.response


def _scope(channel: str, user: str) -> Callable[[], TurnScope | None]:
    return lambda: TurnScope(channel, "chat", IdentityScope(USER_CHANNEL, user))


@pytest.mark.parametrize("channel", ["gateway", "telegram", "scheduler", "cli"])
async def test_tool_calls_for_its_own_agent_on_every_channel(channel: str) -> None:
    central = RecordingCentral(DeviceResponse(True, {"shown": True}))
    tool = NotifyTool(
        get_central=lambda: central,  # type: ignore[arg-type,return-value]
        get_turn_scope=_scope(channel, "marta"),
        agent=DEV,
    )

    result = await tool.execute(title="t", text="x")

    assert result.success
    assert central.calls == [("marta", DEV, "notify")]


async def test_not_granted_reaches_the_model_without_retry_and_says_who_can_fix_it() -> None:
    central = RecordingCentral(DeviceResponse.failure(ERROR_NOT_GRANTED, "only the user"))
    tool = GetLocationTool(
        get_central=lambda: central,  # type: ignore[arg-type,return-value]
        get_turn_scope=_scope("gateway", "marta"),
        agent=DEV,
    )

    result = await tool.execute()

    assert (result.success, result.error, result.retryable) == (False, ERROR_NOT_GRANTED, False)


def test_every_device_tool_documents_not_granted() -> None:
    for tool in build_device_tools(
        get_central=lambda: None, get_turn_scope=lambda: None, workspace=".", agent=DEV
    ):
        assert ERROR_NOT_GRANTED in tool.description


# --- S8: operadores ---------------------------------------------------------------------------


async def test_operator_needs_the_grant_and_the_sharing_of_that_agent(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    central.announce(
        "a",
        {
            "dev": AgentGrant(frozenset({"get_location"}), shared=False),
            "ops": AgentGrant(frozenset({"get_location"}), shared=True),
        },
    )
    phone = Phone(hub, "marta", "a")

    for_dev = await central.call_device("marta", DEV, "get_location", {}, requester=LUIS)
    task = asyncio.create_task(
        central.call_device("marta", OPS, "get_location", {}, requester=LUIS)
    )
    call = await phone.next_call()
    central.resolver("a", call["call_id"], DeviceResponse(True, {"lat": 1}))

    assert for_dev.error == ERROR_NOT_SHARED
    assert (await task).ok
    assert call["agent"] == {"id": "ops", "name": "Ops"}


async def test_operator_without_grant_for_that_agent_is_not_granted(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    _grant(central, "a", "ops", ["get_location"], shared=True)
    Phone(hub, "marta", "a")

    response = await central.call_device("marta", DEV, "get_location", {}, requester=LUIS)

    assert response.error == ERROR_NOT_GRANTED


async def test_operator_without_any_device_connected_is_device_unavailable(
    tmp_path: Path,
) -> None:
    central = DeviceHub(_hub(tmp_path))

    response = await central.call_device("marta", DEV, "get_location", {}, requester=LUIS)

    assert response.error == ERROR_UNAVAILABLE


# --- S6: la tool solo se muestra al agente al que se otorgó ----------------------------------


def _location_for(central: DeviceHub | None, agent: AgentRef, user: str | None) -> GetLocationTool:
    def scope() -> TurnScope | None:
        return TurnScope("gateway", "s", IdentityScope(USER_CHANNEL, user)) if user else None

    return GetLocationTool(get_central=lambda: central, get_turn_scope=scope, agent=agent)


async def test_device_tool_is_available_only_where_the_users_phone_granted_it_to_that_agent(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    _grant(central, "a", "dev", ["get_location"])
    Phone(hub, "marta", "a")

    assert _location_for(central, DEV, "marta").available() is True
    assert _location_for(central, OPS, "marta").available() is False  # otro agente
    assert _location_for(central, DEV, "pepe").available() is False  # otro usuario
    assert _location_for(central, DEV, None).available() is False  # turno sin usuario
    assert _location_for(None, DEV, "marta").available() is False  # canal sin arrancar


async def test_device_tool_is_not_available_while_the_granting_phone_is_offline(
    tmp_path: Path,
) -> None:
    central = DeviceHub(_hub(tmp_path))
    _grant(central, "a", "dev", ["get_location"])

    assert _location_for(central, DEV, "marta").available() is False


async def test_device_tool_is_available_to_reach_a_phone_shared_with_that_agent(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    central.announce(
        "luis-phone",
        {
            "dev": AgentGrant(frozenset({"get_location"}), shared=True),
            "ops": AgentGrant(frozenset({"get_location"}), shared=False),
        },
    )
    Phone(hub, "luis", "luis-phone")

    # Marta no otorgó nada, pero el teléfono de Luis comparte con ``dev``: puede pedirla
    # con ``owner`` (si no es operadora, la ejecución contesta ``not_operator``).
    assert _location_for(central, DEV, "marta").available() is True
    assert _location_for(central, OPS, "marta").available() is False
