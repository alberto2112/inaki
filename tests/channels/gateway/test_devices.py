"""Tools de dispositivo (contrato de la app, S1-S6): anuncio, ``device.tool_call`` a UN
dispositivo, respuesta con 204/404/409, timeouts, ``device_unavailable`` y las tools proxy."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.devices import (
    DeviceHub,
    UnknownCallError,
    CallResolvedError,
    DeviceResponse,
)
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.sessions import SqliteSessions
from inaki.channels.gateway.store import SqliteDevices
from inaki.channels.gateway.device_tools import (
    FindContactTool,
    GetLocationTool,
    NotifyTool,
    SendSmsTool,
    build_device_tools,
)
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.shared.channel_context import TurnScope
from inaki.shared.identity import USER_CHANNEL, IdentityScope
from tests.channels.gateway.conftest import fake_agent, link_async
from tests.conftest import FakeIdentityGate

MARTA = ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)


async def _current() -> bool:
    return True


def _hub(tmp_path: Path) -> EventHub:
    return EventHub(SqliteSessions(tmp_path / "gateway.db"), retention_hours=72)


class Phone:
    """Un flujo SSE abierto de un dispositivo: lee los ``device.tool_call`` que le llegan."""

    def __init__(self, hub: EventHub, user_id: str, device_id: str) -> None:
        self.device_id = device_id
        self.stream = hub.open_stream(user_id, None, _current, 30, device_id=device_id)

    async def next_call(self, timeout: float = 1.0) -> dict[str, Any]:
        chunk = await asyncio.wait_for(self.stream.__anext__(), timeout)
        lines = dict(line.split(": ", 1) for line in chunk.strip().split("\n"))
        assert lines["event"] == "device.tool_call"
        assert "id" not in lines  # transitorio: sin id
        return dict(json.loads(lines["data"]))

    async def nothing(self, timeout: float = 0.05) -> bool:
        try:
            await asyncio.wait_for(self.stream.__anext__(), timeout)
        except TimeoutError:
            return True
        return False

    async def close(self) -> None:
        await self.stream.aclose()


# --- hub -------------------------------------------------------------------------------


async def test_event_device_arrives_only_to_streams_that_device(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    phone_a, phone_b = Phone(hub, "marta", "a"), Phone(hub, "marta", "b")
    phone_luis = Phone(hub, "luis", "a")

    delivered = hub.publish_to_device("marta", "a", "device.tool_call", {"call_id": "x"})

    assert delivered == 1
    assert (await phone_a.next_call())["call_id"] == "x"
    assert await phone_b.nothing()
    assert await phone_luis.nothing()


async def test_device_tool_call_does_not_distribute_per_user(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        await _hub(tmp_path).publish("marta", "device.tool_call", {})


async def test_devices_connected_most_recent_most_old(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    old, new_value = Phone(hub, "marta", "viejo"), Phone(hub, "marta", "nuevo")
    Phone(hub, "marta", "viejo")  # reconecta: ahora es el más reciente

    assert hub.connected_devices("marta") == ["viejo", "nuevo"]
    await old.close()
    await new_value.close()


# --- central ---------------------------------------------------------------------------


async def test_without_device_available_returns_device_unavailable_instant(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    central.announce("a", ["notify"])  # anunciado pero sin flujo abierto
    Phone(hub, "marta", "b")  # flujo abierto pero sin la tool

    response = await asyncio.wait_for(central.call_device("marta", "notify", {}), 0.5)

    assert (response.ok, response.error) == (False, "device_unavailable")
    assert central.in_flight() == 0


async def test_target_is_connected_most_recent_with_tool_enabled(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    central.announce("viejo", ["notify"])
    central.announce("nuevo", ["notify"])
    central.announce("sin_tool", ["get_location"])
    old = Phone(hub, "marta", "viejo")
    new_value = Phone(hub, "marta", "nuevo")
    no_tool = Phone(hub, "marta", "sin_tool")

    task = asyncio.create_task(central.call_device("marta", "notify", {"title": "t", "text": "x"}))
    call = await new_value.next_call()
    central.resolver("nuevo", call["call_id"], DeviceResponse(True, {"shown": True}))

    assert await task == DeviceResponse(ok=True, result={"shown": True})
    assert call["tool"] == "notify"
    assert call["args"] == {"title": "t", "text": "x"}
    assert datetime.fromisoformat(call["expira"].replace("Z", "+00:00")).tzinfo is not None
    assert await old.nothing()
    assert await no_tool.nothing()


async def test_announcement_overwrites_previous_and_ignores_names_unknown(tmp_path: Path) -> None:
    central = DeviceHub(_hub(tmp_path))

    assert central.announce("a", ["send_sms", "notify", "teletransportar"]) == [
        "notify",
        "send_sms",
    ]
    assert central.announce("a", ["get_location"]) == ["get_location"]
    assert central.announced("a") == {"get_location"}


@pytest.mark.parametrize(
    ("tool", "seconds"),
    [("notify", 30.0), ("get_location", 30.0), ("send_sms", 120.0), ("find_contact", 30.0)],
)
def test_timeouts_contract(tool: str, seconds: float) -> None:
    from inaki.channels.gateway.devices import TIMEOUTS_SECONDS

    assert TIMEOUTS_SECONDS[tool] == seconds


async def test_without_response_to_time_is_device_timeout_and_late_is_unknown(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub, timeouts={"notify": 0.05})
    central.announce("a", ["notify"])
    phone = Phone(hub, "marta", "a")

    task = asyncio.create_task(central.call_device("marta", "notify", {}))
    call = await phone.next_call()
    response = await task

    assert response.error == "device_timeout"
    with pytest.raises(UnknownCallError):
        central.resolver("a", call["call_id"], DeviceResponse(True, {"shown": True}))


async def test_other_device_cannot_reply_and_second_response_is_resolved(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    central.announce("a", ["get_location"])
    phone = Phone(hub, "marta", "a")

    task = asyncio.create_task(central.call_device("marta", "get_location", {}))
    call_id = (await phone.next_call())["call_id"]
    with pytest.raises(UnknownCallError):
        central.resolver("intruso", call_id, DeviceResponse(True, {"lat": 0}))
    with pytest.raises(UnknownCallError):
        central.resolver("a", "no-existe", DeviceResponse(True, {"lat": 0}))
    central.resolver("a", call_id, DeviceResponse.failure("permission_denied"))
    with pytest.raises(CallResolvedError):
        central.resolver("a", call_id, DeviceResponse(True, {"lat": 0}))

    assert (await task).error == "permission_denied"


async def test_turn_cancelled_does_not_leave_call_pending(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    central.announce("a", ["notify"])
    phone = Phone(hub, "marta", "a")

    task = asyncio.create_task(central.call_device("marta", "notify", {}))
    call_id = (await phone.next_call())["call_id"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert central.in_flight() == 0
    with pytest.raises(UnknownCallError):
        central.resolver("a", call_id, DeviceResponse(True, {"shown": True}))


# --- rutas -----------------------------------------------------------------------------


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
        agents={"dev": fake_agent("dev")},
        rate_limit_per_minute=1000,
    )
    await app.state.sessions.ensure_schema()
    headers = {
        "a": await link_async(store, gate, MARTA, "a", "tok-a"),
        "b": await link_async(store, gate, MARTA, "b", "tok-b"),
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://t") as client:
        yield client, app, headers


async def test_put_device_tools_returns_accepted_and_saves_per_device(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    client, app, h = http

    r = await client.put(
        "/v1/device/tools", json={"tools": ["notify", "send_sms", "otra"]}, headers=h["a"]
    )

    assert r.status_code == 200
    assert r.json() == {"tools": ["notify", "send_sms"], "shared_with_operators": False}
    assert app.state.devices.announced("a") == {"notify", "send_sms"}
    assert app.state.devices.announced("b") == frozenset()


async def test_paths_device_require_bearer(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    client, _, _ = http

    r1 = await client.put("/v1/device/tools", json={"tools": []})
    r2 = await client.post("/v1/device/tool-calls/x", json={"estado": "ok", "resultado": {}})

    assert (r1.status_code, r2.status_code) == (401, 401)


async def test_post_tool_call_204_404_other_device_and_409_duplicate(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    client, app, h = http
    central: DeviceHub = app.state.devices
    await client.put("/v1/device/tools", json={"tools": ["notify"]}, headers=h["a"])
    phone = Phone(app.state.hub, "marta", "a")

    task = asyncio.create_task(central.call_device("marta", "notify", {"title": "t", "text": "x"}))
    call_id = (await phone.next_call())["call_id"]
    body = {"estado": "ok", "resultado": {"shown": True}}

    other = await client.post(f"/v1/device/tool-calls/{call_id}", json=body, headers=h["b"])
    ok = await client.post(f"/v1/device/tool-calls/{call_id}", json=body, headers=h["a"])
    dup = await client.post(f"/v1/device/tool-calls/{call_id}", json=body, headers=h["a"])
    nothing = await client.post("/v1/device/tool-calls/zzz", json=body, headers=h["a"])

    assert other.status_code == 404 and other.json()["error"] == "llamada_desconocida"
    assert ok.status_code == 204 and ok.content == b""
    assert dup.status_code == 409 and dup.json()["error"] == "llamada_resuelta"
    assert nothing.status_code == 404 and set(nothing.json()) == {"error", "detalle"}
    assert await task == DeviceResponse(ok=True, result={"shown": True})


async def test_post_tool_call_error_arrives_with_class_and_detail(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    client, app, h = http
    central: DeviceHub = app.state.devices
    central.announce("a", ["send_sms"])
    phone = Phone(app.state.hub, "marta", "a")

    task = asyncio.create_task(central.call_device("marta", "send_sms", {"to": ["1"], "text": "x"}))
    call_id = (await phone.next_call())["call_id"]
    r = await client.post(
        f"/v1/device/tool-calls/{call_id}",
        json={"estado": "error", "error": "rejected_by_user", "detalle": "no"},
        headers=h["a"],
    )

    assert r.status_code == 204
    assert await task == DeviceResponse.failure("rejected_by_user", "no")


@pytest.mark.parametrize(
    "body",
    [
        {"estado": "ok"},
        {"estado": "error"},
        {"estado": "quizas", "resultado": {}},
        {"estado": "ok", "resultado": {}, "extra": 1},
    ],
)
async def test_post_tool_call_with_body_inconsistent_is_422(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]], body: dict[str, Any]
) -> None:
    client, _, h = http

    r = await client.post("/v1/device/tool-calls/x", json=body, headers=h["a"])

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"


def test_path_events_opens_stream_with_device_id(
    make_client: Callable[..., TestClient],
    store: SqliteDevices,
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
) -> None:
    from tests.channels.gateway.conftest import link

    client = make_client()
    asyncio.run(store.ensure_schema())
    h = link(store, fake_identity_gate, marta, "tel-1", "tok-1")
    hub = client.app.state.hub  # type: ignore[attr-defined]
    calls: list[dict[str, object]] = []
    original = hub.open_stream

    def spy(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        calls.append(dict(kwargs))
        return original(*args, **kwargs)

    hub.open_stream = spy
    asyncio.run(hub.close())  # el flujo termina enseguida: no cuelga el test
    with client.stream("GET", "/v1/events", headers=h):
        pass

    assert calls[-1]["device_id"] == "tel-1"


# --- tools proxy -----------------------------------------------------------------------


class FakeCentral:
    def __init__(self, response: DeviceResponse) -> None:
        self.response = response
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call_device(
        self, user_id: str, tool: str, args: dict[str, Any]
    ) -> DeviceResponse:
        self.calls.append((user_id, tool, args))
        return self.response


def _scope_of(user: str | None) -> Callable[[], TurnScope | None]:
    identity = IdentityScope(USER_CHANNEL, user) if user else None
    return lambda: TurnScope("gateway", "sesion", identity)


def test_tools_device_with_its_schemas() -> None:
    tools = {
        t.name: t
        for t in build_device_tools(
            get_central=lambda: None, get_turn_scope=_scope_of(None)
        )
    }

    assert set(tools) == {"notify", "get_location", "send_sms", "find_contact"}
    assert tools["notify"].parameters_schema["required"] == ["title", "text"]
    assert set(tools["get_location"].parameters_schema["properties"]) == {"owner"}
    to = tools["send_sms"].parameters_schema["properties"]["to"]
    assert (to["type"], to["minItems"], to["maxItems"]) == ("array", 1, 20)
    assert tools["find_contact"].parameters_schema["required"] == ["query"]
    assert "find_contact" in tools["send_sms"].description


async def test_tool_calls_phone_user_turn() -> None:
    central = FakeCentral(DeviceResponse(True, {"lat": 40.4, "lon": -3.7}))
    tool = GetLocationTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"))  # type: ignore[arg-type,return-value]

    result = await tool.execute()

    assert result.success
    assert json.loads(result.output) == {"lat": 40.4, "lon": -3.7}
    assert central.calls == [("marta", "get_location", {})]


async def test_without_user_linked_tool_is_device_unavailable_without_calling() -> None:
    central = FakeCentral(DeviceResponse(True, {}))
    group = lambda: TurnScope("telegram", "-100", IdentityScope("telegram", "-100"))  # noqa: E731
    for scope in (_scope_of(None), group, lambda: None):
        tool = NotifyTool(get_central=lambda: central, get_turn_scope=scope)  # type: ignore[arg-type,return-value]
        result = await tool.execute(title="t", text="x")
        assert (result.success, result.error) == (False, "device_unavailable")
    assert central.calls == []


async def test_without_channel_tool_is_device_unavailable() -> None:
    tool = NotifyTool(get_central=lambda: None, get_turn_scope=_scope_of("marta"))

    result = await tool.execute(title="t", text="x")

    assert (result.success, result.error) == (False, "device_unavailable")


async def test_error_phone_arrives_model_with_class_and_detail() -> None:
    central = FakeCentral(DeviceResponse.failure("device_timeout", "120 s"))
    tool = SendSmsTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"))  # type: ignore[arg-type,return-value]

    result = await tool.execute(to=["+34600000000"], text="hola")

    assert not result.success
    assert result.error == "device_timeout"
    assert result.retryable is False  # el SMS pudo salir: reintentar lo duplicaría
    assert json.loads(result.output) == {"error": "device_timeout", "detalle": "120 s"}


async def test_confirmation_timeout_arrives_model_and_does_not_retry_only() -> None:
    central = FakeCentral(DeviceResponse.failure("confirmation_timeout", "no answer"))
    tool = SendSmsTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"))  # type: ignore[arg-type,return-value]

    result = await tool.execute(to=["+34600000000"], text="hola")

    assert (result.success, result.error, result.retryable) == (False, "confirmation_timeout", False)
    assert json.loads(result.output) == {"error": "confirmation_timeout", "detalle": "no answer"}
    assert "confirmation_timeout" in SendSmsTool.description


@pytest.mark.parametrize(
    "kwargs",
    [
        {"to": [], "text": "hola"},
        {"to": [str(i) for i in range(21)], "text": "hola"},
        {"to": ["1", ""], "text": "hola"},
        {"to": ["1"], "text": "  "},
        {"text": "hola"},
    ],
)
async def test_send_sms_validates_recipients_and_text_without_calling(kwargs: dict[str, Any]) -> None:
    central = FakeCentral(DeviceResponse(True, {}))
    tool = SendSmsTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"))  # type: ignore[arg-type,return-value]

    result = await tool.execute(**kwargs)

    assert result.error == "invalid_args"
    assert central.calls == []


async def test_send_sms_travels_with_list_recipients() -> None:
    central = FakeCentral(DeviceResponse(True, {"results": []}))
    tool = SendSmsTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"))  # type: ignore[arg-type,return-value]

    await tool.execute(to=[" +34600000000", "611"], text="hola")

    assert central.calls == [
        ("marta", "send_sms", {"to": ["+34600000000", "611"], "text": "hola"})
    ]


async def test_find_contact_travels_with_query_and_returns_contacts() -> None:
    contacts = {"contacts": [{"name": "Isabelle Martin", "numbers": ["+34600111222"]}]}
    central = FakeCentral(DeviceResponse(True, contacts))
    tool = FindContactTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"))  # type: ignore[arg-type,return-value]

    result = await tool.execute(query="  isabelle ")

    assert result.success
    assert json.loads(result.output) == contacts
    assert central.calls == [("marta", "find_contact", {"query": "isabelle"})]


@pytest.mark.parametrize("kwargs", [{}, {"query": "  "}, {"query": 3}])
async def test_find_contact_without_query_is_invalid_args_without_calling(kwargs: dict[str, Any]) -> None:
    central = FakeCentral(DeviceResponse(True, {}))
    tool = FindContactTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"))  # type: ignore[arg-type,return-value]

    result = await tool.execute(**kwargs)

    assert result.error == "invalid_args"
    assert central.calls == []


@pytest.mark.parametrize(
    ("error", "retryable"),
    [("device_timeout", True), ("permission_denied", False), ("tool_disabled", False)],
)
async def test_find_contact_only_retries_timeout(error: str, retryable: bool) -> None:
    central = FakeCentral(DeviceResponse.failure(error))
    tool = FindContactTool(get_central=lambda: central, get_turn_scope=_scope_of("marta"))  # type: ignore[arg-type,return-value]

    result = await tool.execute(query="isabelle")

    assert (result.error, result.retryable) == (error, retryable)


async def test_find_contact_announced_is_accepted(tmp_path: Path) -> None:
    central = DeviceHub(_hub(tmp_path))
    assert central.announce("a", ["send_sms", "find_contact"]) == ["find_contact", "send_sms"]


# --- compartir con operadores --------------------------------------------------------------

from datetime import timezone  # noqa: E402

from inaki.channels.gateway.devices import (  # noqa: E402
    ERROR_NOT_SHARED,
    Requester,
)
from inaki.identity.domain.user import User  # noqa: E402

LUIS = Requester(id="luis", name="Luis")


async def test_announcement_saves_if_device_shares_and_by_default_no(
    tmp_path: Path,
) -> None:
    central = DeviceHub(_hub(tmp_path))

    central.announce("a", ["notify"], shared=True)
    central.announce("b", ["notify"])

    assert (central.shared("a"), central.shared("b")) == (True, False)
    central.announce("a", ["notify"])  # el anuncio es estado completo: pisa también el flag
    assert central.shared("a") is False


async def test_other_user_only_arrives_to_device_that_shares_and_carries_requester(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    central.announce("privado", ["get_location"])
    central.announce("compartido", ["get_location"], shared=True)
    phone_shared = Phone(hub, "marta", "compartido")
    phone_private = Phone(hub, "marta", "privado")  # el más reciente, pero no comparte

    task = asyncio.create_task(
        central.call_device("marta", "get_location", {}, requester=LUIS)
    )
    call = await phone_shared.next_call()

    assert call["requested_by"] == {"id": "luis", "name": "Luis"}
    assert await phone_private.nothing()
    central.resolver("compartido", call["call_id"], DeviceResponse(True, {"lat": 1}))
    assert (await task).ok


async def test_call_own_does_not_carry_requested_by(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    central.announce("a", ["notify"], shared=True)
    phone = Phone(hub, "marta", "a")

    task = asyncio.create_task(central.call_device("marta", "notify", {"title": "t", "text": "x"}))
    call = await phone.next_call()

    assert "requested_by" not in call
    central.resolver("a", call["call_id"], DeviceResponse(True, {"shown": True}))
    await task


async def test_without_device_shared_other_user_receives_not_shared(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    central.announce("a", ["get_location"])
    phone = Phone(hub, "marta", "a")

    response = await central.call_device("marta", "get_location", {}, requester=LUIS)

    assert (response.ok, response.error) == (False, ERROR_NOT_SHARED)
    assert await phone.nothing()


async def test_without_any_device_connected_other_user_receives_device_unavailable(
    tmp_path: Path,
) -> None:
    central = DeviceHub(_hub(tmp_path))

    response = await central.call_device("marta", "get_location", {}, requester=LUIS)

    assert response.error == "device_unavailable"


async def test_put_device_tools_accepts_and_returns_shared_with_operators(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    client, app, h = http

    with_ = await client.put(
        "/v1/device/tools",
        json={"tools": ["notify"], "shared_with_operators": True},
        headers=h["a"],
    )
    without = await client.put("/v1/device/tools", json={"tools": ["notify"]}, headers=h["b"])

    assert with_.json() == {"tools": ["notify"], "shared_with_operators": True}
    assert without.json() == {"tools": ["notify"], "shared_with_operators": False}
    assert app.state.devices.shared("a") is True
    assert app.state.devices.shared("b") is False


class CentralWithRequester(FakeCentral):
    def __init__(self, response: DeviceResponse) -> None:
        super().__init__(response)
        self.requesters: list[Requester | None] = []

    async def call_device(  # type: ignore[override]
        self,
        user_id: str,
        tool: str,
        args: dict[str, Any],
        *,
        requester: Requester | None = None,
    ) -> DeviceResponse:
        self.requesters.append(requester)
        return await super().call_device(user_id, tool, args)


class FakeDirectory:
    def __init__(self, *users: User) -> None:
        self.users = list(users)

    async def list_users(self) -> list[User]:
        return self.users


def _u(id_: str, name: str, role: UserRole = UserRole.GUEST, revoked: bool = False) -> User:
    revoked_at = datetime(2026, 1, 1, tzinfo=timezone.utc) if revoked else None
    return User(id=id_, name=name, role=role, revoked_at=revoked_at)


ALBERTO = _u("alberto", "Alberto Pérez", UserRole.OPERATOR)
OPERATOR = _u("marta", "Marta", UserRole.OPERATOR)
PARENT = _u("padre", "Papá")


def _location(
    central: FakeCentral, who: str, directory: FakeDirectory | None
) -> GetLocationTool:
    return GetLocationTool(
        get_central=lambda: central,  # type: ignore[arg-type,return-value]
        get_turn_scope=_scope_of(who),
        get_directory=(lambda: directory) if directory else None,  # type: ignore[arg-type,return-value]
    )


async def test_operator_calls_phone_other_per_its_name_without_accents_nor_uppercase() -> None:
    central = CentralWithRequester(DeviceResponse(True, {"lat": 1.0}))
    tool = _location(central, "marta", FakeDirectory(ALBERTO, OPERATOR, PARENT))

    result = await tool.execute(owner="  alberto perez ")

    assert result.success
    assert central.calls == [("alberto", "get_location", {})]
    assert central.requesters == [Requester(id="marta", name="Marta")]


async def test_owner_also_accepts_per_id() -> None:
    central = CentralWithRequester(DeviceResponse(True, {}))
    tool = _location(central, "marta", FakeDirectory(ALBERTO, OPERATOR))

    await tool.execute(owner="alberto")

    assert central.calls == [("alberto", "get_location", {})]


async def test_guest_no_arrives_phone_other() -> None:
    central = CentralWithRequester(DeviceResponse(True, {}))
    tool = _location(central, "padre", FakeDirectory(ALBERTO, PARENT))

    result = await tool.execute(owner="Alberto Pérez")

    assert (result.success, result.error, result.retryable) == (
        False,
        "not_operator",
        False,
    )
    assert central.calls == []


async def test_owner_unknown_or_revoked_is_unknown_owner() -> None:
    central = CentralWithRequester(DeviceResponse(True, {}))
    revoked = _u("ex", "Exa", UserRole.OPERATOR, revoked=True)
    tool = _location(central, "marta", FakeDirectory(OPERATOR, revoked))

    for owner in ("Nadie", "Exa", "ex"):
        result = await tool.execute(owner=owner)
        assert result.error == "unknown_owner"
    assert central.calls == []


async def test_two_users_with_same_name_is_ambiguous_owner_with_candidates() -> None:
    central = CentralWithRequester(DeviceResponse(True, {}))
    tool = _location(
        central,
        "marta",
        FakeDirectory(OPERATOR, _u("ana-1", "Ana"), _u("ana-2", "ANA")),
    )

    result = await tool.execute(owner="ana")

    assert result.error == "ambiguous_owner"
    detail = json.loads(result.output)["detalle"]
    assert "ana-1" in detail and "ana-2" in detail
    assert central.calls == []


async def test_owner_that_is_own_user_is_call_usual() -> None:
    central = CentralWithRequester(DeviceResponse(True, {}))
    tool = _location(central, "padre", FakeDirectory(ALBERTO, PARENT))

    result = await tool.execute(owner="papá")

    assert result.success
    assert central.calls == [("padre", "get_location", {})]
    assert central.requesters == [None]


async def test_owner_empty_is_call_usual() -> None:
    central = CentralWithRequester(DeviceResponse(True, {}))
    tool = _location(central, "padre", None)

    await tool.execute(owner="  ")

    assert central.calls == [("padre", "get_location", {})]


async def test_not_shared_arrives_model_without_retry() -> None:
    central = CentralWithRequester(DeviceResponse.failure(ERROR_NOT_SHARED, "x"))
    tool = _location(central, "marta", FakeDirectory(ALBERTO, OPERATOR))

    result = await tool.execute(owner="alberto")

    assert (result.error, result.retryable) == (ERROR_NOT_SHARED, False)


def test_all_tools_device_accept_owner_optional() -> None:
    for tool in build_device_tools(
        get_central=lambda: None, get_turn_scope=_scope_of(None)
    ):
        assert tool.parameters_schema["properties"]["owner"]["type"] == "string"
        assert "owner" not in tool.parameters_schema.get("required", [])
        assert "not_shared" in tool.description


@pytest.mark.parametrize("owner", ["Ana", "Nadie", "ana-1"])
async def test_guest_no_discovers_other_users_per_owner(owner: str) -> None:
    central = CentralWithRequester(DeviceResponse(True, {}))
    tool = _location(
        central, "padre", FakeDirectory(PARENT, _u("ana-1", "Ana"), _u("ana-2", "Ana"))
    )

    result = await tool.execute(owner=owner)

    assert result.error == "not_operator"
    assert "ana-" not in result.output
    assert central.calls == []


async def test_operator_revoked_no_arrives_phone_other() -> None:
    central = CentralWithRequester(DeviceResponse(True, {}))
    revoked_one = _u("marta", "Marta", UserRole.OPERATOR, revoked=True)
    tool = _location(central, "marta", FakeDirectory(ALBERTO, revoked_one))

    result = await tool.execute(owner="alberto")

    assert result.error == "not_operator"
    assert central.calls == []


async def test_turn_without_user_with_owner_is_device_unavailable() -> None:
    central = CentralWithRequester(DeviceResponse(True, {}))
    tool = _location(central, None, FakeDirectory(ALBERTO))  # type: ignore[arg-type]

    result = await tool.execute(owner="alberto")

    assert result.error == "device_unavailable"
    assert central.calls == []


async def test_reannounce_without_field_leaves_share(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = DeviceHub(hub)
    central.announce("a", ["get_location"], shared=True)
    central.announce("a", ["get_location"])
    Phone(hub, "marta", "a")

    response = await central.call_device("marta", "get_location", {}, requester=LUIS)

    assert response.error == ERROR_NOT_SHARED
