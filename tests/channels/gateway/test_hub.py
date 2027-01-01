"""Hub SSE: durables con ``id`` y retención, transitorios sin ``id``, ``Last-Event-ID``,
``resync``, heartbeat que corta si el vínculo desapareció y cierre ordenado."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.sessions import SqliteSessions

T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self) -> None:
        self.now_ts = T0

    def __call__(self) -> datetime:
        return self.now_ts


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def sessions(tmp_path: Path) -> SqliteSessions:
    return SqliteSessions(tmp_path / "gateway.db")


@pytest.fixture
def hub(sessions: SqliteSessions, clock: Clock) -> EventHub:
    return EventHub(sessions, retention_hours=72, clock=clock)


async def _current() -> bool:
    return True


def _parse(chunk: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in chunk.strip("\n").split("\n"):
        key, _, value = line.partition(": ")
        fields[key] = value
    return fields


async def _take(stream: AsyncIterator[str], n: int) -> list[str]:
    return [await asyncio.wait_for(anext(stream), timeout=2) for _ in range(n)]


async def test_durable_has_id_and_transient_does_not(hub: EventHub) -> None:
    stream = hub.open_stream("marta", None, _current, 5)

    seq = await hub.publish("marta", "session.created", {"session": {"session_id": "s1"}}, True)
    await hub.publish("marta", "turn.started", {"session_id": "s1"}, False)

    durable, transient = (_parse(c) for c in await _take(stream, 2))
    assert durable["event"] == "session.created"
    assert durable["id"] == str(seq)
    assert json.loads(durable["data"]) == {"session": {"session_id": "s1"}}
    assert transient["event"] == "turn.started"
    assert "id" not in transient
    await stream.aclose()


async def test_fan_out_reaches_all_user_devices_and_nobody_else(
    hub: EventHub,
) -> None:
    mobile = hub.open_stream("marta", None, _current, 5)
    tablet = hub.open_stream("marta", None, _current, 5)
    foreign = hub.open_stream("luis", None, _current, 0.05)

    await hub.publish("marta", "unread.changed", {"session_id": "s1", "no_leidos": 2}, True)

    assert _parse((await _take(mobile, 1))[0])["event"] == "unread.changed"
    assert _parse((await _take(tablet, 1))[0])["event"] == "unread.changed"
    assert (await _take(foreign, 1))[0].startswith(": ping")  # lo de Marta no es suyo
    for f in (mobile, tablet, foreign):
        await f.aclose()


async def test_transient_is_neither_saved_nor_replayed(
    hub: EventHub, sessions: SqliteSessions
) -> None:
    await hub.publish("marta", "turn.thinking", {"session_id": "s1"}, False)

    assert await sessions.events_since("marta", 0) == []
    stream = hub.open_stream("marta", 0, _current, 0.05)
    assert (await _take(stream, 1))[0].startswith(": ping")
    await stream.aclose()


async def test_last_event_id_replays_later_durables_and_stays_live(
    hub: EventHub,
) -> None:
    s1 = await hub.publish("marta", "session.created", {"n": 1}, True)
    await hub.publish("marta", "session.updated", {"n": 2}, True)
    await hub.publish("luis", "session.updated", {"n": 99}, True)  # de otro usuario
    await hub.publish("marta", "message.created", {"n": 3}, True)

    stream = hub.open_stream("marta", s1, _current, 5)
    duplicates = [_parse(c) for c in await _take(stream, 2)]
    assert [json.loads(r["data"])["n"] for r in duplicates] == [2, 3]

    await hub.publish("marta", "unread.changed", {"n": 4}, True)
    alive = _parse((await _take(stream, 1))[0])
    assert json.loads(alive["data"])["n"] == 4
    assert int(alive["id"]) > int(duplicates[-1]["id"])
    await stream.aclose()


async def test_resync_if_id_is_older_than_retention_keeps(hub: EventHub, clock: Clock) -> None:
    old = await hub.publish("marta", "session.created", {"n": 1}, True)
    clock.now_ts = T0 + timedelta(hours=73)
    recent = await hub.publish("marta", "session.updated", {"n": 2}, True)
    assert await hub.purge() == 1

    stream = hub.open_stream("marta", old, _current, 5)
    first = _parse((await _take(stream, 1))[0])
    assert first["event"] == "resync"
    assert first["data"] == "{}"
    assert "id" not in first
    # Y sigue en vivo; lo conservado NO se reproduce (la app recarga todo).
    await hub.publish("marta", "session.updated", {"n": 3}, True)
    assert json.loads(_parse((await _take(stream, 1))[0])["data"])["n"] == 3
    assert recent > old
    await stream.aclose()


async def test_id_within_retention_does_not_fire_resync(hub: EventHub, clock: Clock) -> None:
    first = await hub.publish("marta", "session.created", {"n": 1}, True)
    clock.now_ts = T0 + timedelta(hours=73)
    await hub.publish("marta", "session.updated", {"n": 2}, True)
    await hub.purge()  # se va el primero; el cliente ya había visto hasta el segundo
    stream = hub.open_stream("marta", first + 1, _current, 0.05)

    assert (await _take(stream, 1))[0].startswith(": ping")
    await stream.aclose()


async def test_purge_deletes_only_expired(
    hub: EventHub, sessions: SqliteSessions, clock: Clock
) -> None:
    await hub.publish("marta", "session.created", {}, True)
    clock.now_ts = T0 + timedelta(hours=71)
    await hub.publish("marta", "session.updated", {}, True)
    clock.now_ts = T0 + timedelta(hours=73)

    assert await hub.purge() == 1
    assert [e.kind for e in await sessions.events_since("marta", 0)] == ["session.updated"]


async def test_heartbeat_closes_stream_if_link_disappeared(hub: EventHub) -> None:
    linked = True

    async def current() -> bool:
        return linked

    stream = hub.open_stream("marta", None, current, 0.02)
    assert (await _take(stream, 1))[0] == ": ping\n\n"

    linked = False  # ``unlink`` / ``revoke`` desde el CLI
    with pytest.raises(StopAsyncIteration):
        await _take(stream, 5)
    assert hub.subscribers("marta") == 0


async def test_close_emits_server_restarting_and_ends_streams(hub: EventHub) -> None:
    one = hub.open_stream("marta", None, _current, 5)
    dos = hub.open_stream("luis", None, _current, 5)

    await hub.close()

    for stream in (one, dos):
        event = _parse((await _take(stream, 1))[0])
        assert event["event"] == "server.restarting"
        assert "id" not in event
        with pytest.raises(StopAsyncIteration):
            await _take(stream, 1)
    assert hub.subscribers("marta") == 0
    await hub.close()  # idempotente


async def test_new_stream_after_close_ends_immediately(hub: EventHub) -> None:
    await hub.close()

    stream = hub.open_stream("marta", None, _current, 5)

    with pytest.raises(StopAsyncIteration):
        await _take(stream, 1)


async def test_unknown_or_cross_durability_types_are_rejected(hub: EventHub) -> None:
    with pytest.raises(ValueError):
        await hub.publish("marta", "inventado", {}, False)
    with pytest.raises(ValueError):
        await hub.publish("marta", "turn.started", {}, True)
    with pytest.raises(ValueError):
        await hub.publish("marta", "session.created", {}, False)


# --- correcciones del verificador independiente ------------------------------------------


async def test_revoked_with_continuous_traffic_stream_cuts_within_one_interval(
    hub: EventHub,
) -> None:
    linked = True

    async def current() -> bool:
        return linked

    stream = hub.open_stream("marta", None, current, 0.1)

    async def traffic() -> None:
        while True:
            await hub.publish("marta", "turn.thinking", {"session_id": "s1"}, False)
            await asyncio.sleep(0.01)

    sender = asyncio.create_task(traffic())
    try:
        await _take(stream, 3)  # el tráfico fluye con el vínculo vivo
        linked = False
        received = 0
        cut_off = False
        for _ in range(200):
            try:
                await _take(stream, 1)
            except StopAsyncIteration:
                cut_off = True
                break
            received += 1
        # Un intervalo (0.1 s) a ~100 eventos/s ⇒ ~10 chunks de margen; antes seguía sin fin.
        assert cut_off and received <= 20
    finally:
        sender.cancel()
    assert hub.subscribers("marta") == 0


async def test_purge_between_reading_retention_and_replay_fires_resync(
    hub: EventHub, sessions: SqliteSessions, clock: Clock
) -> None:
    first = await hub.publish("marta", "session.created", {"n": 1}, True)
    clock.now_ts = T0 + timedelta(hours=73)
    await hub.publish("marta", "session.updated", {"n": 2}, True)

    original = sessions.events_since

    async def with_purge_in_between(user_id: str, seq: int):  # type: ignore[no-untyped-def]
        events = await original(user_id, seq)
        await hub.purge()  # la purga corre entre las dos lecturas
        return events

    sessions.events_since = with_purge_in_between  # type: ignore[method-assign]
    stream = hub.open_stream("marta", first - 1, _current, 5)

    assert _parse((await _take(stream, 1))[0])["event"] == "resync"
    await stream.aclose()


async def test_invalid_last_event_id_emits_resync_and_stays_live(hub: EventHub) -> None:
    stream = hub.open_stream("marta", None, _current, 5, resync=True)

    assert _parse((await _take(stream, 1))[0])["event"] == "resync"
    await hub.publish("marta", "unread.changed", {"n": 1}, True)
    assert _parse((await _take(stream, 1))[0])["event"] == "unread.changed"
    await stream.aclose()


async def test_id_ahead_of_the_server_emits_resync_and_later_events_are_delivered(
    hub: EventHub,
) -> None:
    """Un servidor restaurado de un backup: el cliente vio eventos que ya no existen y los
    nuevos vuelven a usar esos ``seq``; sin ``resync`` se descartarían por ya vistos."""
    last = await hub.publish("marta", "session.created", {"n": 1}, True)
    stream = hub.open_stream("marta", last + 5, _current, 5)

    assert _parse((await _take(stream, 1))[0])["event"] == "resync"
    await hub.publish("marta", "message.created", {"n": 2}, True)
    assert json.loads(_parse((await _take(stream, 1))[0])["data"])["n"] == 2
    await stream.aclose()


async def test_id_of_a_deleted_last_event_does_not_fire_resync(
    hub: EventHub, sessions: SqliteSessions
) -> None:
    await hub.publish("marta", "session.created", {"session_id": "s1"}, True)
    last = await hub.publish("marta", "message.created", {"session_id": "s1"}, True)
    async with sessions._connect() as db:
        await db.execute("DELETE FROM eventos WHERE seq = ?", (last,))
        await db.commit()

    stream = hub.open_stream("marta", last, _current, 0.05)

    assert (await _take(stream, 1))[0].startswith(": ping")
    await stream.aclose()


async def test_aclose_of_never_started_stream_releases_subscriber(
    hub: EventHub,
) -> None:
    stream = hub.open_stream("marta", None, _current, 5)
    assert hub.subscribers("marta") == 1

    await stream.aclose()

    assert hub.subscribers("marta") == 0


async def test_replay_with_concurrent_publishes_gives_exact_ids_without_duplicates(
    hub: EventHub,
) -> None:
    base = await hub.publish("marta", "session.created", {"n": 0}, True)
    for n in range(1, 4):
        await hub.publish("marta", "session.updated", {"n": n}, True)
    stream = hub.open_stream("marta", base, _current, 5)

    async def publish_more() -> None:
        for n in range(4, 10):
            await hub.publish("marta", "session.updated", {"n": n}, True)
            await asyncio.sleep(0)

    sender = asyncio.create_task(publish_more())
    received = [_parse(c) for c in await _take(stream, 9)]
    await sender

    ids = [int(r["id"]) for r in received]
    assert ids == list(range(base + 1, base + 10))
    assert [json.loads(r["data"])["n"] for r in received] == list(range(1, 10))
    await stream.aclose()


async def test_full_queue_closes_stream_and_releases_subscriber(
    hub: EventHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("inaki.channels.gateway.hub._MAX_PENDING", 2)
    stream = hub.open_stream("marta", None, _current, 5)

    for _ in range(3):  # nadie consume: la tercera desborda
        await hub.publish("marta", "turn.thinking", {"session_id": "s1"}, False)

    assert hub.subscribers("marta") == 0
    with pytest.raises(StopAsyncIteration):
        await _take(stream, 1)


async def test_a_removed_device_receives_what_was_pending_before_it_closes(
    hub: EventHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Aunque ya tocara revalidar el vínculo, que a esas alturas no existe."""

    async def gone() -> bool:
        return False

    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr("inaki.channels.gateway.hub.time", clock)
    stream = hub.open_stream("marta", None, gone, 5, device_id="movil")
    reading = asyncio.create_task(_take(stream, 1))
    await asyncio.sleep(0.01)
    clock.monotonic = lambda: 100.0
    hub.publish_to_device("marta", "movil", "device.tool_cancel", {"call_id": "c1"})
    hub.close_device("marta", "movil")

    assert _parse((await reading)[0])["event"] == "device.tool_cancel"
    with pytest.raises(StopAsyncIteration):
        await stream.__anext__()
