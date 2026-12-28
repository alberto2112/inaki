"""Ciclo de vida del listener: arranque ruidoso, parada idempotente, aviso de bind no local."""

from __future__ import annotations

import asyncio
import logging
import socket
from pathlib import Path

import httpx
import pytest

from inaki.channels.gateway.channel import GatewayChannel
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.kernel.ports.channel_port import ChannelState
from tests.channels.gateway.conftest import fake_agent
from tests.conftest import FakeIdentityGate


@pytest.fixture(autouse=True)
def _home(tmp_path: Path):
    from inaki.config.home import set_inaki_home

    set_inaki_home(tmp_path)
    yield
    set_inaki_home(None)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _channel(port: int, host: str = "127.0.0.1") -> GatewayChannel:
    cfg = GatewayListenerConfig(host=host, port=port)
    return GatewayChannel(cfg, {"dev": fake_agent("dev")}, FakeIdentityGate())


async def test_starts_serves_and_stops_idempotent() -> None:
    port = _free_port()
    channel = _channel(port)

    await channel.start()
    try:
        async with httpx.AsyncClient(verify=False) as c:
            r = await c.get(f"https://127.0.0.1:{port}/v1/me")
            assert r.status_code == 401
            r = await c.get(f"https://127.0.0.1:{port}/admin")
            assert r.status_code == 404
    finally:
        await channel.stop()
        await channel.stop()  # idempotente

    with pytest.raises(httpx.TransportError):
        async with httpx.AsyncClient(verify=False) as c:
            await c.get(f"https://127.0.0.1:{port}/v1/me")


async def test_port_occupied_fails_in_start() -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        channel = _channel(int(busy.getsockname()[1]))

        with pytest.raises(OSError):
            await channel.start()
    await channel.stop()  # stop tras un start fallido tampoco rompe


async def test_stop_without_start_is_harmless() -> None:
    await _channel(_free_port()).stop()


async def test_bind_no_loopback_warns_cf_connecting_ip(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    channel = _channel(_free_port(), host="0.0.0.0")  # noqa: S104
    await channel.start()
    try:
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("CF-Connecting-IP" in r.getMessage() for r in warnings)
    finally:
        await channel.stop()


async def test_bind_loopback_does_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    channel = _channel(_free_port())
    await channel.start()
    try:
        assert not any("CF-Connecting-IP" in r.getMessage() for r in caplog.records)
    finally:
        await channel.stop()


async def test_stop_warns_server_restarting_and_closes_sse_without_hanging_shutdown(
    tmp_path: Path,
) -> None:
    from inaki.channels.gateway.auth import hash_token
    from inaki.kernel.domain.identity import UserRole, ResolvedUser

    port = _free_port()
    gate = FakeIdentityGate()
    cfg = GatewayListenerConfig(host="127.0.0.1", port=port, sse_heartbeat_seconds=1)
    channel = GatewayChannel(cfg, {"dev": fake_agent("dev")}, gate)
    await channel.start()
    marta = ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)
    await channel._store.create("d1", "Pixel", hash_token("tok"))  # noqa: SLF001
    gate.register("gateway", "d1", marta)

    lines: list[str] = []
    async with httpx.AsyncClient(timeout=10, verify=False) as c:
        async with c.stream(
            "GET",
            f"https://127.0.0.1:{port}/v1/events",
            headers={"Authorization": "Bearer tok"},
        ) as r:
            assert r.status_code == 200
            await channel.hub.publish("marta", "turn.started", {"session_id": "s1"}, False)
            stopped = asyncio.create_task(channel.stop())
            async for line in r.aiter_lines():
                lines.append(line)
            await asyncio.wait_for(stopped, timeout=10)

    assert "event: turn.started" in lines
    assert "event: server.restarting" in lines
    assert not any(line.startswith("id:") for line in lines)


async def test_start_purges_events_expired_and_stop_cancels_purges(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    cfg = GatewayListenerConfig(host="127.0.0.1", port=_free_port(), event_retention_hours=1)
    channel = GatewayChannel(cfg, {"dev": fake_agent("dev")}, FakeIdentityGate())
    old = datetime.now(timezone.utc) - timedelta(hours=5)
    await channel._sessions.add_event("marta", "session.created", {}, old)  # noqa: SLF001

    await channel.start()
    try:
        for _ in range(100):  # la purga inicial corre en una tarea de fondo
            if not await channel._sessions.events_since("marta", 0):  # noqa: SLF001
                break
            await asyncio.sleep(0.02)
        assert await channel._sessions.events_since("marta", 0) == []  # noqa: SLF001
    finally:
        await channel.stop()
    assert channel._purge is None  # noqa: SLF001


async def test_stop_drains_turn_in_flight_before_close_streams(tmp_path: Path, history) -> None:
    """Contrato de ``IChannel.stop``: la respuesta que se le debe al usuario sale antes."""
    from inaki.agents.scope_registry import InMemoryScopeRegistryAdapter
    from inaki.kernel.conversation_history import ConversationHistory
    from inaki.kernel.domain.identity import UserRole, ResolvedUser

    release = asyncio.Event()
    has_started = asyncio.Event()

    class _RunAgent:
        async def execute(self, **kw: object) -> str:
            has_started.set()
            await release.wait()
            return "respuesta tardía"

    agent = fake_agent(
        "dev",
        history,
        run_agent=_RunAgent(),
        scope_registry=InMemoryScopeRegistryAdapter(),
        history=ConversationHistory(history, "dev"),
    )
    channel = GatewayChannel(
        GatewayListenerConfig(port=_free_port()),
        {"dev": agent},  # type: ignore[dict-item]
        FakeIdentityGate(),
        drain_wait=5.0,
    )
    marta = ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)
    session = await channel.delivery._service.create("marta", "dev")
    await channel.turns.start(marta, session, "hola")
    await asyncio.wait_for(has_started.wait(), 2)

    asyncio.get_running_loop().call_later(0.05, release.set)
    await channel.stop()

    events = await channel._sessions.events_since("marta", 0)
    assert [e.kind for e in events][-3:] == ["message.created", "session.updated", "turn.finished"]
    assert events[-3].payload["message"]["content"] == "respuesta tardía"


async def test_stop_cancels_turns_ephemeral_and_sweep() -> None:
    """``stop()`` drena los efímeros (cancelando los que no terminan) y para el barrido."""
    entry = asyncio.Event()
    release = asyncio.Event()

    class _Agent:
        async def execute_injected(self, **_: object) -> object:
            entry.set()
            await release.wait()
            raise AssertionError("no debió terminar")

    from tests.channels.gateway.test_ephemeral import MARTA

    cfg = GatewayListenerConfig(host="127.0.0.1", port=_free_port())
    channel = GatewayChannel(
        cfg,
        {"dev": fake_agent("dev", run_agent=_Agent())},
        FakeIdentityGate(),  # type: ignore[arg-type]
    )
    await channel.start()
    assert channel._sweep is not None and not channel._sweep.done()
    sweep = channel._sweep

    stream = await channel.ephemerals.start(
        MARTA, "dev", "eph-0123456789", history=[], status=None, data_size=2, text="hola"
    )
    events: list[str] = []

    async def read() -> None:
        async for chunk in stream:
            events.append(chunk)

    reader = asyncio.create_task(read())
    await asyncio.wait_for(entry.wait(), 2)

    channel._drain_wait = 0.05
    await channel.stop()
    await asyncio.wait_for(reader, 2)
    await channel.stop()  # idempotente

    assert sweep.done()
    assert any("turn.failed" in e and "cancelado" in e for e in events)


async def test_stop_drains_persistent_and_ephemeral_to_time() -> None:
    """El peor caso de ``stop()`` es UNA espera de drenaje, no la suma de las dos."""
    started: list[str] = []
    both = asyncio.Event()

    def _fake(name: str):
        async def drain(_: float) -> None:
            started.append(name)
            if len(started) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 1)  # solo sale si el otro también arrancó

        return drain

    channel = _channel(_free_port())
    channel.turns.drain = _fake("turnos")  # type: ignore[method-assign]
    channel.ephemerals.drain = _fake("efimeros")  # type: ignore[method-assign]
    await channel.start()
    await channel.stop()
    assert sorted(started) == ["efimeros", "turnos"]


async def test_serves_tls_with_certificate_home_and_keeps_restart(
    tmp_path: Path,
) -> None:
    import ssl

    from cryptography import x509

    from inaki.channels.gateway.tls import load_certificate, pin

    port = _free_port()
    channel = _channel(port)
    await channel.start()
    try:
        served = await asyncio.to_thread(ssl.get_server_certificate, ("127.0.0.1", port))
    finally:
        await channel.stop()
    saved = load_certificate(tmp_path / "data" / "gateway_tls")
    assert saved is not None
    assert pin(x509.load_pem_x509_certificate(served.encode())) == pin(saved)

    channel = _channel(port)
    await channel.start()
    try:
        again = await asyncio.to_thread(ssl.get_server_certificate, ("127.0.0.1", port))
    finally:
        await channel.stop()
    assert again == served


async def test_in_plaintext_not_served() -> None:
    port = _free_port()
    channel = _channel(port)
    await channel.start()
    try:
        with pytest.raises(httpx.TransportError):
            async with httpx.AsyncClient() as c:
                await c.get(f"http://127.0.0.1:{port}/v1/me")
    finally:
        await channel.stop()


async def _two_requests_with_different_cf(host: str) -> int:
    """Status de la 2.ª petición desde el mismo socket con otra ``CF-Connecting-IP``."""
    port = _free_port()
    cfg = GatewayListenerConfig(host=host, port=port, rate_limit_per_minute=1)
    channel = GatewayChannel(cfg, {"dev": fake_agent("dev")}, FakeIdentityGate())
    await channel.start()
    try:
        async with httpx.AsyncClient(verify=False) as c:
            url = f"https://127.0.0.1:{port}/v1/me"
            await c.get(url, headers={"CF-Connecting-IP": "203.0.113.1"})
            r = await c.get(url, headers={"CF-Connecting-IP": "203.0.113.2"})
            return r.status_code
    finally:
        await channel.stop()


async def test_in_interface_publishes_rate_limit_uses_ip_socket() -> None:
    assert await _two_requests_with_different_cf("0.0.0.0") == 429  # noqa: S104


async def test_in_loopback_rate_limit_trusts_in_cf_connecting_ip() -> None:
    assert await _two_requests_with_different_cf("127.0.0.1") == 401


async def test_stop_does_not_cut_download_in_progress() -> None:
    from starlette.responses import StreamingResponse

    port = _free_port()
    channel = _channel(port)
    chunk, chunks = b"x" * 65536, 30

    async def _slow():  # ~2 s: más que la gracia de cierre
        for _ in range(chunks):
            yield chunk
            await asyncio.sleep(0.07)

    channel._app.add_api_route(  # noqa: SLF001
        "/v1/lento", lambda: StreamingResponse(_slow()), methods=["GET"]
    )
    await channel.start()
    received = 0
    stopped: asyncio.Task[None] | None = None
    try:
        async with httpx.AsyncClient(verify=False, timeout=20) as c:
            async with c.stream("GET", f"https://127.0.0.1:{port}/v1/lento") as r:
                async for block in r.aiter_bytes():
                    received += len(block)
                    if stopped is None:
                        stopped = asyncio.create_task(channel.stop())
    finally:
        if stopped is not None:
            await stopped
        await channel.stop()

    assert received == len(chunk) * chunks


async def test_in_interface_publishes_uvicorn_does_not_read_headers_proxy() -> None:
    channel = _channel(_free_port(), host="0.0.0.0")  # noqa: S104
    await channel.start()
    try:
        assert channel._server is not None  # noqa: SLF001
        assert channel._server.config.proxy_headers is False  # noqa: SLF001
    finally:
        await channel.stop()


async def test_status_follows_the_server() -> None:
    port = _free_port()
    channel = _channel(port)
    assert (await channel.status()).state is ChannelState.STOPPED

    await channel.start()
    status = await channel.status()
    assert (status.name, status.agents, status.state) == ("gateway", ("dev",), ChannelState.OK)
    assert status.detail == f"127.0.0.1:{port}"

    assert channel._server is not None and channel._task is not None
    channel._server.should_exit = True  # the server dies on its own
    await channel._task
    assert (await channel.status()).state is ChannelState.ERROR

    await channel.stop()
    assert (await channel.status()).state is ChannelState.STOPPED


async def test_status_after_a_failed_start() -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        channel = _channel(int(busy.getsockname()[1]))
        with pytest.raises(OSError):
            await channel.start()

    status = await channel.status()

    assert (status.state, status.detail) == (ChannelState.ERROR, "no arrancó (OSError)")
