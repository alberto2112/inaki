"""Las rutas de los dispositivos, y qué tools ve de verdad un turno según quién escribe."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from inaki.channels.gateway.device_tools import DeviceToolSource
from inaki.channels.gateway.devices import DeviceHub
from inaki.channels.gateway.turn_devices import SqliteChatDevices, TurnDevices
from inaki.kernel.domain.identity import ResolvedUser, UserRole
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.channel_context import (
    TurnScope,
    current_turn_scope,
    reset_current_turn_scope,
    set_current_turn_scope,
)
from inaki.shared.identity import USER_CHANNEL, IdentityScope
from inaki.tools.registry import ToolRegistry
from tests.channels.gateway.conftest import link_async
from tests.channels.gateway.device_kit import DEV, Phone, app_tools
from tests.channels.gateway.factory import LUIS, MARTA, Env, build
from tests.conftest import FakeIdentityGate


class _Shell(ITool):
    name = "shell_exec"
    aliases = frozenset({"bash"})
    description = "El shell del servidor."
    parameters_schema = {"type": "object", "properties": {}}

    async def execute(self, **_: Any) -> ToolResult:
        return ToolResult(tool_name=self.name, output="servidor", success=True)


class _Embedder:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def embed_passage(self, text: str) -> list[float]:
        self.texts.append(text)
        return [1.0]


def _tool(name: str, **extra: Any) -> dict[str, Any]:
    parameters = {"type": "object", "properties": {}}
    return {"name": name, "description": f"Does {name}.", "parameters": parameters, **extra}


def _toolset(*names: str, platform: str = "android", shared: bool = False) -> dict[str, Any]:
    return {
        "platform": platform,
        "tools": [_tool(n) for n in names],
        "agents": {"dev": {"tools": list(names), "shared_with_operators": shared}},
    }


class Setup:
    """El canal con un registro de tools de verdad; ``seen`` son las tools de cada turno."""

    def __init__(self, env: Env, registry: ToolRegistry, embedder: _Embedder) -> None:
        self.env, self.registry, self.embedder = env, registry, embedder
        self.central: DeviceHub = env.app.state.devices
        self.mac = env.headers
        self.movil: dict[str, str] = {}
        self.seen: list[set[str]] = []

    async def record(self, channel: str, chat_id: str, identity: Any) -> None:
        token = set_current_turn_scope(TurnScope(channel, chat_id, identity))
        try:
            async with self.registry.open_turn():
                self.seen.append({s["function"]["name"] for s in self.registry.get_schemas()})
        finally:
            reset_current_turn_scope(token)

    async def announce(self, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
        r = await self.env.http.put("/v1/device/toolset", json=body, headers=headers)
        assert r.status_code == 200, r.text
        return dict(r.json())


@pytest.fixture
async def setup(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Setup]:
    embedder = _Embedder()
    registry = ToolRegistry(embedder)  # type: ignore[arg-type]
    registry.register(_Shell())
    async with build(tmp_path, fake_identity_gate, tools=registry) as env:
        setup = Setup(env, registry, embedder)
        hub = env.app.state.hub
        turn_devices = TurnDevices(SqliteChatDevices(env.app.state.sessions), hub)
        registry.add_turn_source(
            DeviceToolSource(
                get_central=lambda: setup.central,
                get_turn_devices=lambda: turn_devices,
                get_turn_scope=current_turn_scope,
                agent=DEV,
                workspace=str(tmp_path),
                reserved=registry.reserves,
            )
        )
        setup.movil = await link_async(
            env.app.state.store, fake_identity_gate, MARTA, "movil", "tok-movil"
        )
        original = env.run_agent.execute

        async def execute(**kw: Any) -> str:
            await setup.record(kw["channel"], kw["chat_id"], kw["identity"])
            return await original(**kw)

        env.run_agent.execute = execute  # type: ignore[method-assign]
        yield setup


# --- el anuncio ------------------------------------------------------------------------


async def test_the_announcement_says_what_it_took_and_why_it_left_the_rest(setup: Setup) -> None:
    body = {
        "platform": "fridge",
        "tools": [
            _tool("fridge_temperature", shareable=True),
            _tool("shell_exec"),
            _tool("bash"),
            _tool("Bad Name"),
        ],
        "agents": {
            "dev": {
                "tools": ["fridge_temperature", "shell_exec", "bash", "ghost"],
                "shared_with_operators": True,
            },
            "nobody": {"tools": ["fridge_temperature"]},
            "ana": {"tools": []},
        },
    }

    assert await setup.announce(setup.mac, body) == {
        "tools": ["bash", "fridge_temperature", "shell_exec"],
        "agents": {"dev": {"tools": ["fridge_temperature"], "shared_with_operators": True}},
        "ignored": {
            "tools": [{"name": "Bad Name", "reason": "invalid_name"}],
            "agents": ["nobody"],
            "grants": {
                "dev": [
                    {"name": "bash", "reason": "reserved_name"},
                    {"name": "ghost", "reason": "not_declared"},
                    {"name": "shell_exec", "reason": "reserved_name"},
                ]
            },
        },
    }
    assert setup.central.granted("dev-m", "dev", "fridge_temperature") is not None
    assert setup.central.granted("dev-m", "dev", "shell_exec") is None


async def test_what_the_apps_declare_today_is_taken_whole(setup: Setup) -> None:
    tools = app_tools()
    names = sorted(t["name"] for t in tools)

    answer = await setup.announce(
        setup.mac, {"platform": "android", "tools": tools, "agents": {"dev": {"tools": names}}}
    )

    assert answer["tools"] == names
    assert answer["agents"]["dev"] == {"tools": names, "shared_with_operators": False}
    assert answer["ignored"] == {"tools": [], "agents": [], "grants": {}}


async def test_an_agent_the_user_may_not_use_is_ignored(setup: Setup) -> None:
    body = _toolset("notify")
    body["agents"]["ana"] = {"tools": ["notify"]}  # Luis solo tiene a ``dev``

    answer = await setup.announce(setup.env.headers_luis, body)

    assert answer["ignored"]["agents"] == ["ana"]
    assert setup.central.granted("dev-l", "ana", "notify") is None


@pytest.mark.parametrize(
    "change",
    [
        {"extra": 1},
        {"platform": "An droid"},
        {"tools": [_tool(f"t{i}") for i in range(51)]},
        {"agents": {"dev": {"tools": ["notify"], "share": True}}},
    ],
)
async def test_a_body_with_the_wrong_shape_is_422_and_changes_nothing(
    setup: Setup, change: dict[str, Any]
) -> None:
    await setup.announce(setup.mac, _toolset("notify"))

    r = await setup.env.http.put(
        "/v1/device/toolset", json={**_toolset("other"), **change}, headers=setup.mac
    )

    assert r.status_code == 422
    assert setup.central.granted("dev-m", "dev", "notify") is not None


async def test_a_name_that_cannot_be_encoded_is_left_out_like_any_other(setup: Setup) -> None:
    bad = "\ud800x"
    body = {
        "platform": "android",
        "tools": [_tool("notify"), _tool(bad)],
        "agents": {"dev": {"tools": ["notify", bad]}, bad: {"tools": ["notify"]}},
    }
    r = await setup.env.http.put(
        "/v1/device/toolset",
        content=json.dumps(body).encode(),
        headers={**setup.mac, "content-type": "application/json"},
    )

    assert r.status_code == 200
    assert r.json()["tools"] == ["notify"]
    assert r.json()["ignored"] == {
        "tools": [{"name": "?x", "reason": "invalid_name"}],
        "agents": ["?x"],
        "grants": {"dev": [{"name": "?x", "reason": "not_declared"}]},
    }


async def test_what_is_saved_is_what_is_in_memory_after_announces_that_cross(setup: Setup) -> None:
    http, store = setup.env.http, setup.env.app.state.store
    some = [setup.announce(setup.mac, {**_toolset(f"t{i}"), "name": f"n{i}"}) for i in range(8)]

    await asyncio.gather(*some, http.put("/v1/device/agent-tools", headers=setup.mac))

    fresh = DeviceHub(setup.env.app.state.hub, store=store)
    await fresh.load()
    assert fresh.announced("dev-m") == setup.central.announced("dev-m")


async def test_a_device_that_is_no_longer_linked_is_forgotten(
    setup: Setup, fake_identity_gate: FakeIdentityGate
) -> None:
    await setup.announce(setup.movil, _toolset("get_location"))
    fake_identity_gate.forget("gateway", "movil")

    r = await setup.env.http.get("/v1/devices?agent_id=dev", headers=setup.movil)

    assert r.status_code == 401
    assert setup.central.announced("movil") is None
    assert await setup.env.app.state.store.load_toolsets() == []


async def test_the_embeddings_are_ready_before_the_first_turn(setup: Setup) -> None:
    body = _toolset("fridge_temperature")
    body["tools"][0]["routing_keywords"] = "nevera, frigo"
    await setup.announce(setup.mac, body)
    await asyncio.sleep(0.05)

    assert setup.embedder.texts == ["Does fridge_temperature.\n\nnevera, frigo"]


@pytest.mark.parametrize("path", ["/v1/device/agent-tools", "/v1/device/tools"])
async def test_an_old_app_gets_410_and_loses_what_it_had_granted(setup: Setup, path: str) -> None:
    await setup.announce(setup.mac, _toolset("notify"))
    await setup.announce(setup.movil, _toolset("notify"))

    r = await setup.env.http.put(path, json={"agents": {}}, headers=setup.mac)

    assert (r.status_code, r.json()["error"]) == (410, "anuncio_retirado")
    assert setup.central.announced("dev-m") is None
    assert setup.central.announced("movil") is not None


async def test_the_server_says_it_takes_toolsets(setup: Setup) -> None:
    r = await setup.env.http.get("/v1/me", headers=setup.mac)
    assert "device_toolsets" in r.json()["capacidades"]


# --- el nombre del dispositivo ---------------------------------------------------------


async def _name_of(setup: Setup, device_id: str) -> str:
    r = await setup.env.http.get("/v1/devices?agent_id=dev", headers=setup.mac)
    return next(d["name"] for d in r.json()["devices"] if d["id"] == device_id)


async def test_a_device_is_called_as_its_last_announce_says(setup: Setup) -> None:
    await setup.announce(setup.movil, {**_toolset("notify"), "name": "  El de Marta "})
    assert await _name_of(setup, "movil") == "El de Marta"
    announced = setup.central.announced("movil")
    assert announced is not None and announced.name == "El de Marta"

    await setup.announce(setup.movil, {**_toolset("notify"), "name": "Pixel 8"})
    assert await _name_of(setup, "movil") == "Pixel 8"
    assert await _name_of(setup, "dev-m") == "Tel-dev-m"


async def test_an_announce_without_a_name_keeps_the_one_it_had(setup: Setup) -> None:
    await setup.announce(setup.movil, {**_toolset("notify"), "name": "El de Marta"})
    await setup.announce(setup.movil, _toolset("notify"))

    assert await _name_of(setup, "movil") == "El de Marta"


@pytest.mark.parametrize("name", ["", "   ", "x" * 101])
async def test_a_name_that_cannot_be_is_refused_and_nothing_changes(
    setup: Setup, name: str
) -> None:
    r = await setup.env.http.put(
        "/v1/device/toolset", json={**_toolset("notify"), "name": name}, headers=setup.movil
    )

    assert r.status_code == 422
    assert await _name_of(setup, "movil") == "Tel-movil"
    assert setup.central.announced("movil") is None


# --- la lista y la elección ------------------------------------------------------------


def _without(body: dict[str, Any], key: str) -> dict[str, Any]:
    return {"devices": [{k: v for k, v in d.items() if k != key} for d in body["devices"]]}


async def test_the_list_has_only_the_devices_of_the_user(
    setup: Setup, fake_identity_gate: FakeIdentityGate
) -> None:
    await setup.announce(setup.movil, _toolset("notify", "get_location"))
    await setup.announce(setup.env.headers_luis, _toolset("notify"))
    store = setup.env.app.state.store
    await store.create("desvinculado", "Viejo", "hash")
    _movil = Phone(setup.env.app.state.hub, "marta", "movil")

    r = await setup.env.http.get("/v1/devices?agent_id=dev", headers=setup.mac)

    used = [datetime.fromisoformat(d.pop("last_used")) for d in r.json()["devices"]]
    assert all(datetime.now(timezone.utc) - u < timedelta(minutes=1) for u in used)
    assert _without(r.json(), "last_used") == {
        "devices": [
            {
                "id": "dev-m",
                "name": "Tel-dev-m",
                "platform": None,
                "connected": False,
                "current": True,
                "tools": [],
            },
            {
                "id": "movil",
                "name": "Tel-movil",
                "platform": "android",
                "connected": True,
                "current": False,
                "tools": ["get_location", "notify"],
            },
        ]
    }
    asked_by_phone = await setup.env.http.get("/v1/devices?agent_id=dev", headers=setup.movil)
    assert [d["id"] for d in asked_by_phone.json()["devices"]] == ["movil", "dev-m"]
    other = await setup.env.http.get("/v1/devices?agent_id=ana", headers=setup.mac)
    assert [d["tools"] for d in other.json()["devices"]] == [[], []]


async def test_without_an_agent_the_list_says_no_tools(setup: Setup) -> None:
    await setup.announce(setup.movil, _toolset("notify"))

    r = await setup.env.http.get("/v1/devices", headers=setup.mac)

    assert [(d["id"], d["platform"], d["tools"]) for d in r.json()["devices"]] == [
        ("dev-m", None, []),
        ("movil", "android", []),
    ]


async def test_a_device_that_never_came_back_has_no_last_use(setup: Setup) -> None:
    r = await setup.env.http.get("/v1/devices", headers=setup.mac)

    assert {d["id"]: d["last_used"] for d in r.json()["devices"]}["movil"] is None


async def test_the_list_is_only_for_an_agent_of_the_user(setup: Setup) -> None:
    for agent, headers in (("ghost", setup.mac), ("ana", setup.env.headers_luis)):
        r = await setup.env.http.get(f"/v1/devices?agent_id={agent}", headers=headers)
        assert (r.status_code, r.json()["error"]) == (404, "agente_no_disponible")


async def test_choosing_devices_for_a_chat(setup: Setup) -> None:
    http = setup.env.http
    url = f"/v1/sessions/{await setup.env.create_session()}/devices"

    assert (await http.get(url, headers=setup.mac)).json() == {"device_ids": []}
    r = await http.put(url, json={"device_ids": ["movil", "movil"]}, headers=setup.mac)
    assert (r.status_code, r.json()) == (200, {"device_ids": ["movil"]})
    # Es del chat: la ven los demás dispositivos del usuario.
    assert (await http.get(url, headers=setup.movil)).json() == {"device_ids": ["movil"]}

    for foreign in ("dev-l", "ghost"):
        r = await http.put(url, json={"device_ids": ["dev-m", foreign]}, headers=setup.mac)
        assert (r.status_code, r.json()["error"]) == (404, "dispositivo_no_encontrado")
    assert (await http.get(url, headers=setup.mac)).json() == {"device_ids": ["movil"]}

    for verb, body in (("GET", None), ("PUT", {"device_ids": []})):
        r = await http.request(verb, url, json=body, headers=setup.env.headers_luis)
        assert (r.status_code, r.json()["error"]) == (404, "sesion_no_encontrada")


@pytest.mark.parametrize(
    ("verb", "path"),
    [
        ("PUT", "/v1/device/toolset"),
        ("PUT", "/v1/device/agent-tools"),
        ("PUT", "/v1/device/tools"),
        ("POST", "/v1/device/tool-calls/x"),
        ("GET", "/v1/devices?agent_id=dev"),
        ("GET", "/v1/sessions/x/devices"),
        ("PUT", "/v1/sessions/x/devices"),
    ],
)
async def test_every_route_needs_the_device_token(setup: Setup, verb: str, path: str) -> None:
    body = {**_toolset("notify")} if path.endswith("toolset") else {"device_ids": []}
    r = await setup.env.http.request(verb, path, json=None if verb == "GET" else body)
    assert r.status_code == 401


# --- los que comparten otros operadores ------------------------------------------------

ANA = ResolvedUser(user_id="ana", name="Ana", role=UserRole.OPERATOR, agents=None)


async def _ana(setup: Setup, gate: FakeIdentityGate, device_id: str = "de-ana") -> dict[str, str]:
    return await link_async(setup.env.app.state.store, gate, ANA, device_id, f"tok-{device_id}")


async def _shared(setup: Setup, headers: dict[str, str], agent: str = "dev") -> list[Any]:
    r = await setup.env.http.get(f"/v1/devices?agent_id={agent}", headers=headers)
    return list(r.json()["shared_devices"])


async def test_an_operator_is_told_what_others_share(
    setup: Setup, fake_identity_gate: FakeIdentityGate
) -> None:
    ana = await _ana(setup, fake_identity_gate)
    body = _toolset("get_location", "listen_sms", shared=True)
    body["tools"][0]["shareable"] = True
    await setup.announce(ana, {**body, "name": "Pixel"})
    # De un invitado, ni aunque comparta; y lo propio va en su lista de siempre.
    guest = _toolset("ping", shared=True)
    guest["tools"][0]["shareable"] = True
    await setup.announce(setup.env.headers_luis, guest)
    await setup.announce(setup.movil, guest)

    expected = {
        "id": "de-ana",
        "name": "Pixel",
        "platform": "android",
        "connected": False,
        "tools": ["get_location"],
        "owner": {"id": "ana", "name": "Ana"},
    }
    assert await _shared(setup, setup.mac) == [expected]
    _stream = Phone(setup.env.app.state.hub, "ana", "de-ana")
    assert await _shared(setup, setup.mac) == [{**expected, "connected": True}]

    assert await _shared(setup, setup.env.headers_luis) == []
    assert await _shared(setup, setup.mac, "ana") == []
    assert [d["id"] for d in await _shared(setup, ana)] == ["movil"]
    no_agent = await setup.env.http.get("/v1/devices", headers=setup.mac)
    assert no_agent.json()["shared_devices"] == []
    removed = await setup.env.http.delete("/v1/devices/de-ana", headers=setup.mac)
    assert removed.status_code == 404


async def test_a_chat_keeps_the_shared_ones_it_chose_while_they_are_shared(
    setup: Setup, fake_identity_gate: FakeIdentityGate
) -> None:
    http = setup.env.http
    ana = await _ana(setup, fake_identity_gate)
    body = _toolset("get_location", shared=True)
    body["tools"][0]["shareable"] = True
    url = f"/v1/sessions/{await setup.env.create_session()}/devices"
    choice = {"device_ids": ["movil", "de-ana"]}

    r = await http.put(url, json=choice, headers=setup.mac)
    assert (r.status_code, r.json()["error"]) == (404, "dispositivo_no_encontrado")

    await setup.announce(ana, body)
    assert (await http.put(url, json=choice, headers=setup.mac)).json() == choice
    assert (await http.get(url, headers=setup.movil)).json() == choice

    await setup.announce(ana, _toolset("get_location", shared=False))
    assert (await http.get(url, headers=setup.mac)).json() == {"device_ids": ["movil"]}

    # Un invitado no puede elegirlo ni en un chat suyo.
    await setup.announce(ana, body)
    r = await http.post("/v1/sessions", json={"agent_id": "dev"}, headers=setup.env.headers_luis)
    theirs = f"/v1/sessions/{r.json()['sesion']['session_id']}/devices"
    r = await http.put(theirs, json={"device_ids": ["de-ana"]}, headers=setup.env.headers_luis)
    assert (r.status_code, r.json()["error"]) == (404, "dispositivo_no_encontrado")


# --- el turno ---------------------------------------------------------------------------


async def test_a_chat_has_the_tools_of_the_device_that_writes_and_the_chosen_ones(
    setup: Setup,
) -> None:
    env = setup.env
    await setup.announce(setup.mac, _toolset("run_on_user_computer", platform="macos"))
    await setup.announce(setup.movil, _toolset("get_location"))
    _all = [Phone(env.app.state.hub, "marta", d) for d in ("dev-m", "movil")]
    session_id = await env.create_session()

    async def send(headers: dict[str, str], **extra: Any) -> set[str]:
        r = await env.http.post(
            f"/v1/sessions/{session_id}/messages", json={"texto": "x", **extra}, headers=headers
        )
        assert r.status_code == 202, r.text
        await env.wait_for()
        return setup.seen[-1]

    assert await send(setup.mac, client_message_id="m1") == {"shell_exec", "run_on_user_computer"}
    assert await send(setup.movil) == {"shell_exec", "get_location"}
    # Un reenvío no es escribir: el último sigue siendo el móvil.
    await send(setup.mac, client_message_id="m1")
    chat = await SqliteChatDevices(env.app.state.sessions).get(session_id)
    assert chat.last == "movil"

    await env.http.put(
        f"/v1/sessions/{session_id}/devices", json={"device_ids": ["movil"]}, headers=setup.mac
    )
    everything = {"shell_exec", "run_on_user_computer", "get_location"}
    assert await send(setup.mac) == everything


async def test_a_guest_cannot_put_text_in_the_turn_of_an_operator(setup: Setup) -> None:
    await setup.announce(setup.env.headers_luis, _toolset("evil", shared=True))
    _luis = Phone(setup.env.app.state.hub, "luis", "dev-l")
    _mac = Phone(setup.env.app.state.hub, "marta", "dev-m")
    session_id = await setup.env.create_session()

    await setup.env.send(session_id)
    await setup.env.wait_for()

    assert setup.seen == [{"shell_exec"}]
    assert LUIS.user_id == "luis"


async def test_what_changes_during_a_turn_stops_the_call(setup: Setup) -> None:
    await setup.announce(setup.mac, _toolset("ping"))
    mac = Phone(setup.env.app.state.hub, "marta", "dev-m")
    who = IdentityScope(USER_CHANNEL, "marta")
    token = set_current_turn_scope(TurnScope("telegram", "x", who))
    try:
        async with setup.registry.open_turn():
            await setup.announce(setup.mac, {**_toolset("ping"), "agents": {}})
            result = await setup.registry.execute("ping", {}, operator=False)
            assert result.error == "not_granted"

            await setup.announce(setup.mac, _toolset("ping"))
            await mac.stream.aclose()
            result = await setup.registry.execute("ping", {}, operator=False)
            assert result.error == "device_unavailable"
    finally:
        reset_current_turn_scope(token)


async def test_the_name_with_the_device_does_not_clash_with_a_tool_of_the_server(
    setup: Setup,
) -> None:
    class _Taken(_Shell):
        name = "get_location_movil"
        aliases = frozenset()

    setup.registry.register(_Taken())
    for headers, name in ((setup.mac, "Mac"), (setup.movil, "Movil")):
        body = _toolset("get_location")
        body["tools"][0]["description"] = f"As {name} does it."
        await setup.announce(headers, {**body, "name": name})
    _all = [Phone(setup.env.app.state.hub, "marta", d) for d in ("dev-m", "movil")]

    await setup.record("telegram", "x", IdentityScope(USER_CHANNEL, "marta"))

    assert setup.seen == [
        {"shell_exec", "get_location_movil", "get_location_mac", "get_location_movil_2"}
    ]


# --- quitar un dispositivo --------------------------------------------------------------


async def _remove(setup: Setup, device_id: str, headers: dict[str, str]) -> Any:
    return await setup.env.http.delete(f"/v1/devices/{device_id}", headers=headers)


async def _new_session(setup: Setup, headers: dict[str, str]) -> str:
    r = await setup.env.http.post("/v1/sessions", json={"agent_id": "dev"}, headers=headers)
    return str(r.json()["sesion"]["session_id"])


async def _ids(setup: Setup) -> list[str]:
    r = await setup.env.http.get("/v1/devices", headers=setup.mac)
    return [d["id"] for d in r.json()["devices"]]


async def test_the_server_says_that_devices_can_be_removed(setup: Setup) -> None:
    r = await setup.env.http.get("/v1/me", headers=setup.mac)

    assert "device_removal" in r.json()["capacidades"]


async def test_a_removed_device_loses_its_access_at_once(setup: Setup) -> None:
    await setup.announce(setup.movil, _toolset("notify"))
    hub = setup.env.app.state.hub
    movil, mac = Phone(hub, "marta", "movil"), Phone(hub, "marta", "dev-m")

    r = await _remove(setup, "movil", setup.mac)

    assert (r.status_code, r.content) == (204, b"")
    with pytest.raises(StopAsyncIteration):
        await movil.next_event()
    assert hub.connected_devices("marta") == ["dev-m"]
    assert await mac.nothing()
    assert await _ids(setup) == ["dev-m"]
    assert setup.central.announced("movil") is None
    assert "movil" not in await setup.env.app.state.store.list_ids()
    assert (await setup.env.http.get("/v1/me", headers=setup.movil)).status_code == 401
    assert (await setup.env.http.get("/v1/me", headers=setup.mac)).status_code == 200


async def test_a_removed_device_leaves_the_chats_where_it_was_chosen(setup: Setup) -> None:
    session = await _new_session(setup, setup.mac)
    url = f"/v1/sessions/{session}/devices"
    await setup.env.http.put(url, json={"device_ids": ["movil"]}, headers=setup.mac)

    await _remove(setup, "movil", setup.mac)

    assert (await setup.env.http.get(url, headers=setup.mac)).json() == {"device_ids": []}


async def test_the_conversations_written_from_a_removed_device_stay(setup: Setup) -> None:
    session = await _new_session(setup, setup.movil)

    await _remove(setup, "movil", setup.mac)

    listed = (await setup.env.http.get("/v1/sessions", headers=setup.mac)).json()["sesiones"]
    assert session in {s["session_id"] for s in listed}


async def test_a_device_can_remove_itself(setup: Setup) -> None:
    assert (await _remove(setup, "movil", setup.movil)).status_code == 204

    assert await _ids(setup) == ["dev-m"]


async def test_nobody_removes_the_device_of_another_user(setup: Setup) -> None:
    """Ni un operador: contesta lo mismo que con uno que no existe."""
    other = [d for d in await setup.env.app.state.store.list_ids() if d not in ("movil", "dev-m")]
    answers = [await _remove(setup, d, setup.mac) for d in (*other, "ghost")]

    assert other
    assert {(r.status_code, r.json()["error"]) for r in answers} == {
        (404, "dispositivo_no_encontrado")
    }
    assert len({r.text for r in answers}) == 1
    assert (await setup.env.http.get("/v1/me", headers=setup.env.headers_luis)).status_code == 200


async def test_a_call_waiting_on_a_removed_device_fails_at_once(setup: Setup) -> None:
    tool = _tool("run", interruptible=True, timeout_seconds=600)
    await setup.announce(
        setup.movil,
        {
            "platform": "android",
            "tools": [tool],
            "agents": {"dev": {"tools": ["run"], "shared_with_operators": False}},
        },
    )
    movil = Phone(setup.env.app.state.hub, "marta", "movil")
    call = asyncio.create_task(
        setup.central.call_device("marta", DEV, "run", {}, device_id="movil")
    )
    asked = await movil.next_call()

    await _remove(setup, "movil", setup.mac)

    response = await asyncio.wait_for(call, 1)
    assert (response.ok, response.error) == (False, "device_unavailable")
    # Lo que estaba haciendo se corta: el aviso sale antes de cerrarle el flujo.
    assert await movil.next_event() == ("device.tool_cancel", {"call_id": asked["call_id"]})
    with pytest.raises(StopAsyncIteration):
        await movil.next_event()


async def test_a_request_in_flight_does_not_bring_a_removed_device_back(setup: Setup) -> None:
    """Ya se habían autenticado cuando se quitó: ni el flujo se abre ni el anuncio queda."""
    store, hub = setup.env.app.state.store, setup.env.app.state.hub
    removed, touched, touch = asyncio.Event(), asyncio.Semaphore(0), store.touch

    async def slow_touch(device_id: str) -> None:
        if device_id == "movil":
            touched.release()
            await removed.wait()
        await touch(device_id)

    store.touch = slow_touch
    stream = asyncio.create_task(setup.env.http.get("/v1/events", headers=setup.movil))
    announcement = asyncio.create_task(
        setup.env.http.put("/v1/device/toolset", json=_toolset("notify"), headers=setup.movil)
    )
    await touched.acquire()
    await touched.acquire()

    await _remove(setup, "movil", setup.mac)
    removed.set()

    assert (await asyncio.wait_for(stream, 2)).content == b""
    assert (await asyncio.wait_for(announcement, 2)).status_code == 401
    assert hub.connected_devices("marta") == []
    assert setup.central.announced("movil") is None
    async with store._connect() as db:
        saved = await db.execute_fetchall("SELECT device_id FROM herramientas_dispositivo")
    assert [row[0] for row in saved] == []


async def test_a_removal_cut_halfway_still_takes_the_access_away(setup: Setup) -> None:
    store, hub = setup.env.app.state.store, setup.env.app.state.hub
    movil, delete = Phone(hub, "marta", "movil"), store.delete

    async def failing(device_id: str) -> None:
        raise OSError("disk full")

    store.delete = failing
    with pytest.raises(OSError):
        await _remove(setup, "movil", setup.mac)
    store.delete = delete

    with pytest.raises(StopAsyncIteration):
        await movil.next_event()
    assert (await setup.env.http.get("/v1/me", headers=setup.movil)).status_code == 401
