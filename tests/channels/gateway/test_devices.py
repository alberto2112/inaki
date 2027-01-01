"""La central de dispositivos: a cuál va una llamada, cuánto se espera y cómo se contesta."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway import device_routes
from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.devices import (
    CallResolvedError,
    DeviceHub,
    DeviceResponse,
    UnknownCallError,
)
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.domain.identity import ResolvedUser, UserRole
from tests.channels.gateway.conftest import fake_agent, link, link_async
from tests.channels.gateway.device_kit import (
    DEV,
    LUIS,
    OPS,
    Phone,
    announce,
    declare,
    make_hub,
)
from tests.conftest import FakeIdentityGate

MARTA = ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)
JPEG = b"\xff\xd8\xff" + b"0" * 32

Http = tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]]


# --- hub -------------------------------------------------------------------------------


async def test_event_device_arrives_only_to_streams_that_device(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    phone_a, phone_b = Phone(hub, "marta", "a"), Phone(hub, "marta", "b")
    phone_luis = Phone(hub, "luis", "a")

    delivered = hub.publish_to_device("marta", "a", "device.tool_call", {"call_id": "x"})

    assert delivered == 1
    assert (await phone_a.next_call())["call_id"] == "x"
    assert await phone_b.nothing()
    assert await phone_luis.nothing()


async def test_device_tool_call_does_not_distribute_per_user(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        await make_hub(tmp_path).publish("marta", "device.tool_call", {})


async def test_devices_connected_most_recent_most_old(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    _old, _new = Phone(hub, "marta", "viejo"), Phone(hub, "marta", "nuevo")
    _again = Phone(hub, "marta", "viejo")  # reconecta: ahora es el más reciente

    assert hub.connected_devices("marta") == ["viejo", "nuevo"]


# --- a quién llega ---------------------------------------------------------------------


async def test_a_call_reaches_only_the_chosen_device_and_returns_its_answer(
    tmp_path: Path,
) -> None:
    hub = make_hub(tmp_path)
    central = DeviceHub(hub)
    await announce(central, "a", "notify")
    await announce(central, "b", "notify")
    a, b = Phone(hub, "marta", "a"), Phone(hub, "marta", "b")

    task = asyncio.create_task(
        central.call_device("marta", DEV, "notify", {"title": "t"}, device_id="a")
    )
    call = await a.next_call()
    central.resolver("a", call["call_id"], DeviceResponse(True, {"shown": True}))

    assert await task == DeviceResponse(ok=True, result={"shown": True})
    assert call["tool"] == "notify"
    assert call["args"] == {"title": "t"}
    assert call["agent"] == {"id": "dev", "name": "Dev"}
    assert "requested_by" not in call
    assert datetime.fromisoformat(call["expires_at"].replace("Z", "+00:00")).tzinfo is not None
    assert await b.nothing()


async def test_the_permission_is_checked_again_when_the_call_leaves(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    central = DeviceHub(hub)
    await announce(central, "a", "notify")

    async def error(agent: Any = DEV, user: str = "marta") -> str | None:
        answer = central.call_device(user, agent, "notify", {}, device_id="a")
        return (await asyncio.wait_for(answer, 0.5)).error

    assert await error() == "device_unavailable"  # anunciado, sin flujo abierto
    phone = Phone(hub, "marta", "a")
    assert await error(agent=OPS) == "not_granted"  # lo otorgado es por agente
    assert await error(user="luis") == "device_unavailable"  # es de otro usuario
    await announce(central, "a", "get_location")  # la persona la apagó a mitad del turno
    assert await error() == "not_granted"
    assert await phone.nothing()
    assert central.in_flight() == 0


async def test_an_announcement_replaces_the_previous_one_whole(tmp_path: Path) -> None:
    central = DeviceHub(make_hub(tmp_path))
    await announce(central, "a", "notify", "send_sms", shared=True)
    await announce(central, "a", "notify")

    assert central.granted("a", "dev", "notify") is not None
    assert central.granted("a", "dev", "send_sms") is None
    assert central.shared("a", "dev", "notify") is None  # el flag también se pisa


# --- el dispositivo de otro usuario ----------------------------------------------------


async def test_other_user_only_reaches_a_device_that_shares_and_it_says_who_asks(
    tmp_path: Path,
) -> None:
    hub = make_hub(tmp_path)
    central = DeviceHub(hub)
    await announce(central, "privado", "get_location")
    await announce(central, "compartido", "get_location", shared=True)
    shared = Phone(hub, "marta", "compartido")
    private = Phone(hub, "marta", "privado")  # el más reciente, pero no comparte

    task = asyncio.create_task(
        central.call_device("marta", DEV, "get_location", {}, requester=LUIS)
    )
    call = await shared.next_call()

    assert call["requested_by"] == {"id": "luis", "name": "Luis"}
    assert await private.nothing()
    central.resolver("compartido", call["call_id"], DeviceResponse(True, {"lat": 1}))
    assert (await task).ok


async def test_why_another_users_device_cannot_be_used(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    central = DeviceHub(hub)

    async def error() -> str | None:
        answer = central.call_device("marta", DEV, "get_location", {}, requester=LUIS)
        return (await asyncio.wait_for(answer, 0.5)).error

    await announce(central, "a", "get_location", shared=True)
    assert await error() == "device_unavailable"
    phone = Phone(hub, "marta", "a")
    await announce(central, "a", "get_location")
    assert await error() == "not_shared"
    # Compartida en la app, pero declarada como solo del dueño.
    await announce(central, "a", declare("get_location", shareable=False), shared=True)
    assert await error() == "not_shared"
    await announce(central, "a", "notify", shared=True)
    assert await error() == "not_granted"
    assert await phone.nothing()


# --- plazo, corte y respuesta ----------------------------------------------------------


async def test_the_wait_is_the_declared_one(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    hub = make_hub(tmp_path)
    central = DeviceHub(hub, clock=lambda: now)
    run = declare(
        "run",
        parameters={"type": "object", "properties": {"timeout": {"type": "integer"}}},
        timeout_seconds=130,
        timeout_arg={"name": "timeout", "default": 120},
    )
    await announce(central, "mac", run)
    mac = Phone(hub, "marta", "mac")

    task = asyncio.create_task(
        central.call_device("marta", DEV, "run", {"timeout": 300}, device_id="mac")
    )
    call = await mac.next_call()
    central.resolver("mac", call["call_id"], DeviceResponse(True, {}))

    assert (await task).ok
    assert datetime.fromisoformat(call["expires_at"]) - now == timedelta(seconds=430)
    assert await mac.nothing()  # contestada: no hay nada que cortar


async def test_no_answer_in_time_is_device_timeout_and_a_late_one_is_unknown(
    tmp_path: Path,
) -> None:
    hub = make_hub(tmp_path)
    central = DeviceHub(hub)
    await announce(central, "a", declare("notify", timeout_seconds=0.05))
    phone = Phone(hub, "marta", "a")

    response = await central.call_device("marta", DEV, "notify", {}, device_id="a")

    call = await phone.next_call()
    assert response.error == "device_timeout"
    with pytest.raises(UnknownCallError):
        central.resolver("a", call["call_id"], DeviceResponse(True, {"shown": True}))
    # Cortar un ``send_sms`` a medias no es lo que nadie pidió.
    assert await phone.nothing()


async def test_an_interruptible_call_that_ends_early_tells_its_device(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    central = DeviceHub(hub)
    await announce(central, "mac", declare("run", interruptible=True, timeout_seconds=0.05))
    mac, other = Phone(hub, "marta", "mac"), Phone(hub, "marta", "otro")

    await central.call_device("marta", DEV, "run", {}, device_id="mac")
    expired = await mac.next_call()
    assert await mac.next_event() == ("device.tool_cancel", {"call_id": expired["call_id"]})

    await announce(central, "mac", declare("run", interruptible=True))
    task = asyncio.create_task(central.call_device("marta", DEV, "run", {}, device_id="mac"))
    stopped = await mac.next_call()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await mac.next_event() == ("device.tool_cancel", {"call_id": stopped["call_id"]})
    assert await other.nothing()
    assert central.in_flight() == 0


async def test_other_device_cannot_reply_and_second_response_is_resolved(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    central = DeviceHub(hub)
    await announce(central, "a", "get_location")
    phone = Phone(hub, "marta", "a")

    task = asyncio.create_task(central.call_device("marta", DEV, "get_location", {}, device_id="a"))
    call_id = (await phone.next_call())["call_id"]
    with pytest.raises(UnknownCallError):
        central.resolver("intruso", call_id, DeviceResponse(True, {"lat": 0}))
    with pytest.raises(UnknownCallError):
        central.resolver("a", "no-existe", DeviceResponse(True, {"lat": 0}))
    central.resolver("a", call_id, DeviceResponse.failure("permission_denied"))
    with pytest.raises(CallResolvedError):
        central.resolver("a", call_id, DeviceResponse(True, {"lat": 0}))

    assert (await task).error == "permission_denied"


async def test_the_log_never_carries_the_arguments(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hub = make_hub(tmp_path)
    central = DeviceHub(hub)
    await announce(central, "mac", declare("run", timeout_seconds=0.05))
    _mac = Phone(hub, "marta", "mac")

    with caplog.at_level("DEBUG"):
        await central.call_device(
            "marta", DEV, "run", {"command": "echo secreto123"}, device_id="mac"
        )

    assert caplog.records
    assert "secreto123" not in caplog.text


# --- lo anunciado sobrevive a un reinicio ----------------------------------------------


async def test_what_was_announced_survives_a_restart_and_goes_with_the_device(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = SqliteDevices(tmp_path / "gateway.db")
    await store.create("a", "Pixel", "hash-a")
    await store.create("b", "Mac", "hash-b")
    await store.create("roto", "Roto", "hash-c")
    central = DeviceHub(make_hub(tmp_path), store=store)
    await announce(central, "a", "notify", name="Pixel", shared=True)
    await announce(central, "b", "run", name="Mac")
    await store.save_toolset("roto", "marta", "Roto", '{"platform": "x"}')

    async def restarted() -> DeviceHub:
        fresh = DeviceHub(make_hub(tmp_path), store=store)
        await fresh.load()
        return fresh

    fresh = await restarted()
    assert fresh.announced("a") == central.announced("a")
    assert fresh.announced("roto") is None

    await store.delete("a")
    await fresh.clear("b")
    last = await restarted()
    assert last.announced("a") is None
    assert last.announced("b") is None


# --- rutas de respuesta ----------------------------------------------------------------


@pytest.fixture
async def http(tmp_path: Path) -> AsyncIterator[Http]:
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


async def _pending(app: Any, **declared: Any) -> tuple[asyncio.Task[DeviceResponse], str]:
    central: DeviceHub = app.state.devices
    await announce(central, "a", declare("tool", **declared))
    phone = Phone(app.state.hub, "marta", "a")
    task = asyncio.create_task(central.call_device("marta", DEV, "tool", {}, device_id="a"))
    return task, (await phone.next_call())["call_id"]


async def test_post_tool_call_204_404_other_device_and_409_duplicate(http: Http) -> None:
    client, app, h = http
    task, call_id = await _pending(app)
    body = {"status": "ok", "result": {"shown": True}}

    other = await client.post(f"/v1/device/tool-calls/{call_id}", json=body, headers=h["b"])
    ok = await client.post(f"/v1/device/tool-calls/{call_id}", json=body, headers=h["a"])
    dup = await client.post(f"/v1/device/tool-calls/{call_id}", json=body, headers=h["a"])
    nothing = await client.post("/v1/device/tool-calls/zzz", json=body, headers=h["a"])

    assert other.status_code == 404 and other.json()["error"] == "llamada_desconocida"
    assert ok.status_code == 204 and ok.content == b""
    assert dup.status_code == 409 and dup.json()["error"] == "llamada_resuelta"
    assert nothing.status_code == 404 and set(nothing.json()) == {"error", "detalle"}
    assert await task == DeviceResponse(ok=True, result={"shown": True})


async def test_post_tool_call_error_arrives_with_class_and_detail(http: Http) -> None:
    client, app, h = http
    task, call_id = await _pending(app)

    r = await client.post(
        f"/v1/device/tool-calls/{call_id}",
        json={"status": "error", "error": "rejected_by_user", "detail": "no"},
        headers=h["a"],
    )

    assert r.status_code == 204
    assert await task == DeviceResponse.failure("rejected_by_user", "no")


@pytest.mark.parametrize(
    "body",
    [
        {"status": "ok"},
        {"status": "error"},
        {"status": "quizas", "result": {}},
        {"status": "ok", "result": {}, "extra": 1},
        {"estado": "ok", "resultado": {}},
    ],
)
async def test_post_tool_call_with_body_inconsistent_is_422(
    http: Http, body: dict[str, Any]
) -> None:
    client, _, h = http

    r = await client.post("/v1/device/tool-calls/x", json=body, headers=h["a"])

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"


async def test_image_answers_the_call_once_and_only_from_its_device(http: Http) -> None:
    client, app, h = http
    task, call_id = await _pending(app, result="image")
    url = f"/v1/device/tool-calls/{call_id}/image"

    other = await client.post(url, content=JPEG, headers=h["b"])
    ok = await client.post(url, content=JPEG, headers=h["a"])
    dup = await client.post(url, content=JPEG, headers=h["a"])

    assert (other.status_code, ok.status_code, dup.status_code) == (404, 204, 409)
    assert (await task).image == JPEG


async def test_invalid_or_too_large_image_leaves_the_call_open(
    http: Http, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, app, h = http
    monkeypatch.setattr(device_routes, "MAX_CAPTURE_BYTES", 64)
    task, call_id = await _pending(app, result="image")
    url = f"/v1/device/tool-calls/{call_id}/image"

    bad = await client.post(url, content=b"png", headers=h["a"])
    large = await client.post(url, content=JPEG + b"0" * 64, headers=h["a"])

    assert (bad.status_code, bad.json()["error"]) == (422, "imagen_invalida")
    assert (large.status_code, large.json()["error"]) == (413, "imagen_demasiado_grande")
    assert not task.done()
    assert (await client.post(url, content=JPEG, headers=h["a"])).status_code == 204
    assert (await task).ok


async def test_image_is_refused_for_a_tool_that_answers_json(http: Http) -> None:
    client, app, h = http
    task, call_id = await _pending(app)

    r = await client.post(f"/v1/device/tool-calls/{call_id}/image", content=JPEG, headers=h["a"])

    assert (r.status_code, r.json()["error"]) == (422, "llamada_sin_imagen")
    task.cancel()


def test_path_events_opens_stream_with_device_id(
    make_client: Callable[..., TestClient],
    store: SqliteDevices,
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
) -> None:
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


# --- el dispositivo concreto de otro usuario -------------------------------------------


async def test_a_call_to_the_chosen_device_of_another_user(tmp_path: Path) -> None:
    hub = make_hub(tmp_path)
    central = DeviceHub(hub)
    for device_id in ("a", "b"):
        await announce(central, device_id, "ping", shared=True)
    a, b = Phone(hub, "marta", "a"), Phone(hub, "marta", "b")  # ``b``, el más reciente

    call = asyncio.create_task(
        central.call_device("marta", DEV, "ping", {}, device_id="a", requester=LUIS)
    )
    event = await a.next_call()
    assert event["requested_by"] == {"id": "luis", "name": "Luis"}
    central.resolver("a", event["call_id"], DeviceResponse(True, {"ok": 1}))
    assert (await call).ok

    # Dejó de compartir a mitad del turno: no cae en ``b``, que sí comparte.
    await announce(central, "a", "ping", shared=False)
    response = await central.call_device("marta", DEV, "ping", {}, device_id="a", requester=LUIS)
    assert response.error == "not_shared"
    await a.stream.aclose()
    response = await central.call_device("marta", DEV, "ping", {}, device_id="a", requester=LUIS)
    assert response.error == "device_unavailable"
    # Ni se llega al de un tercero nombrando a otro dueño.
    response = await central.call_device("luis", DEV, "ping", {}, device_id="b", requester=LUIS)
    assert response.error == "device_unavailable"
    assert await b.nothing()
