"""``/v1/sessions*``: aislamiento por usuario, Bandeja, renombrar, historial paginado y leídos."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.service import SessionService
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.message import Message, Role
from tests.channels.gateway.conftest import link
from tests.conftest import FakeIdentityGate


@pytest.fixture
def luis() -> ResolvedUser:
    return ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))


@pytest.fixture
def h_marta(store, fake_identity_gate: FakeIdentityGate, marta) -> dict[str, str]:
    return link(store, fake_identity_gate, marta, "dev-m", "tok-marta")


@pytest.fixture
def h_luis(store, fake_identity_gate: FakeIdentityGate, luis) -> dict[str, str]:
    return link(store, fake_identity_gate, luis, "dev-l", "tok-luis")


def _create(client: TestClient, headers: dict[str, str], agent_id: str = "dev") -> dict:
    r = client.post("/v1/sessions", json={"agent_id": agent_id}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["sesion"]


def _events(client: TestClient, user: str, from_value: int = 0) -> list:
    sessions = client.app.state.sessions  # type: ignore[attr-defined]
    return asyncio.run(sessions.events_since(user, from_value))


def test_routes_require_bearer(client: TestClient) -> None:
    assert client.get("/v1/sessions").status_code == 401
    assert client.post("/v1/sessions", json={"agent_id": "dev"}).status_code == 401
    assert client.get("/v1/events").status_code == 401


def test_create_persistent_session_of_allowed_agent(
    client: TestClient, h_marta: dict[str, str]
) -> None:
    session = _create(client, h_marta, "ana")

    assert session["agent_id"] == "ana"
    assert session["tipo"] == "persistente"
    assert session["no_leidos"] == 0
    assert len(session["session_id"]) >= 24
    assert [e.kind for e in _events(client, "marta")] == ["session.created"]


def test_session_ids_sort_by_time_and_do_not_repeat(
    client: TestClient, h_marta: dict[str, str]
) -> None:
    ids = []
    for _ in range(5):
        ids.append(_create(client, h_marta)["session_id"])

    assert len(set(ids)) == 5
    assert ids == sorted(ids)


def test_create_with_disallowed_or_nonexistent_agent_is_404(
    client: TestClient, h_luis: dict[str, str]
) -> None:
    for agent in ("ana", "no-existe"):
        r = client.post("/v1/sessions", json={"agent_id": agent}, headers=h_luis)
        assert r.status_code == 404
        assert r.json()["error"] == "agente_no_disponible"
    assert _events(client, "luis") == []


def test_list_creates_inbox_only_once_per_allowed_agent(
    client: TestClient, h_marta: dict[str, str], h_luis: dict[str, str]
) -> None:
    first = client.get("/v1/sessions", headers=h_marta).json()["sesiones"]
    second = client.get("/v1/sessions", headers=h_marta).json()["sesiones"]

    assert sorted((s["agent_id"], s["tipo"]) for s in first) == [
        ("ana", "bandeja"),
        ("dev", "bandeja"),
    ]
    assert {s["session_id"] for s in first} == {s["session_id"] for s in second}
    # Luis solo tiene permitido ``dev``.
    own = client.get("/v1/sessions", headers=h_luis).json()["sesiones"]
    assert [(s["agent_id"], s["tipo"]) for s in own] == [("dev", "bandeja")]
    assert all(s["trabajando"] is False for s in first)  # sin turnos corriendo


def test_list_brings_persistent_and_inboxes_with_their_shape(
    client: TestClient, h_marta: dict[str, str]
) -> None:
    created = _create(client, h_marta)

    items = client.get("/v1/sessions", headers=h_marta).json()["sesiones"]

    by_id = {s["session_id"]: s for s in items}
    assert set(by_id[created["session_id"]]) >= {
        "session_id",
        "agent_id",
        "tipo",
        "titulo",
        "creada",
        "actualizada",
        "no_leidos",
    }
    assert len(items) == 3  # la persistente + 2 Bandejas


def test_user_neither_sees_nor_touches_other_user_sessions(
    client: TestClient, h_marta: dict[str, str], h_luis: dict[str, str]
) -> None:
    other_one = _create(client, h_marta)["session_id"]

    assert other_one not in {
        s["session_id"] for s in client.get("/v1/sessions", headers=h_luis).json()["sesiones"]
    }
    answers = [
        client.patch(f"/v1/sessions/{other_one}", json={"titulo": "x"}, headers=h_luis),
        client.get(f"/v1/sessions/{other_one}/messages", headers=h_luis),
        client.post(f"/v1/sessions/{other_one}/read", json={"seq": 1}, headers=h_luis),
        client.patch("/v1/sessions/no-existe", json={"titulo": "x"}, headers=h_luis),
    ]
    assert [r.status_code for r in answers] == [404, 404, 404, 404]
    assert {r.json()["error"] for r in answers} == {"sesion_no_encontrada"}


def test_rename_updates_and_emits_session_updated(
    client: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _create(client, h_marta)["session_id"]

    r = client.patch(f"/v1/sessions/{sid}", json={"titulo": "  Vacaciones  "}, headers=h_marta)

    assert r.status_code == 200
    assert r.json()["sesion"]["titulo"] == "Vacaciones"
    last = _events(client, "marta")[-1]
    assert last.kind == "session.updated"
    assert last.payload["session"]["titulo"] == "Vacaciones"


def test_rename_with_empty_title_is_422(client: TestClient, h_marta: dict[str, str]) -> None:
    sid = _create(client, h_marta)["session_id"]

    r = client.patch(f"/v1/sessions/{sid}", json={"titulo": "   "}, headers=h_marta)

    assert r.status_code == 422


def test_rename_title_limit(client: TestClient, h_marta: dict[str, str]) -> None:
    created = _create(client, h_marta)
    assert created["titulo"] is None
    url = f"/v1/sessions/{created['session_id']}"

    assert client.patch(url, json={"titulo": "x" * 200}, headers=h_marta).status_code == 200
    assert client.patch(url, json={"titulo": "x" * 201}, headers=h_marta).status_code == 422


def test_inbox_is_not_renamed(client: TestClient, h_marta: dict[str, str]) -> None:
    inbox = next(
        s
        for s in client.get("/v1/sessions", headers=h_marta).json()["sesiones"]
        if s["tipo"] == "bandeja"
    )

    r = client.patch(f"/v1/sessions/{inbox['session_id']}", json={"titulo": "x"}, headers=h_marta)

    assert r.status_code == 409
    assert r.json()["error"] == "bandeja_no_renombrable"


async def test_service_gives_same_inbox_and_notifies_only_on_creation(
    store, history: SQLiteHistoryStore, tmp_path
) -> None:
    from inaki.channels.gateway.sessions import SqliteSessions

    sessions = SqliteSessions(tmp_path / "gateway.db")
    hub = EventHub(sessions, retention_hours=72)
    service = SessionService(sessions, hub)

    a = await service.inbox("marta", "dev")
    b = await service.inbox("marta", "dev")

    assert a.session_id == b.session_id and a.kind == "bandeja"
    assert [e.kind for e in await sessions.events_since("marta", 0)] == ["session.created"]


async def _populate(h: SQLiteHistoryStore, agent_id: str, sid: str, n: int) -> None:
    for i in range(n):
        await h.append(agent_id, Message(role=Role.USER, content=f"m{i}"), "gateway", sid)


def test_paginated_session_history(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore
) -> None:
    sid = _create(client, h_marta)["session_id"]
    asyncio.run(_populate(history, "dev", sid, 5))

    r = client.get(f"/v1/sessions/{sid}/messages?limit=2", headers=h_marta).json()
    assert [m["content"] for m in r["mensajes"]] == ["m4", "m3"]
    assert set(r["mensajes"][0]) >= {"id", "role", "content", "timestamp"}
    assert r["mensajes"][0]["role"] == "user"
    assert r["siguiente"] == r["mensajes"][-1]["id"]

    r2 = client.get(
        f"/v1/sessions/{sid}/messages?limit=2&before={r['siguiente']}", headers=h_marta
    ).json()
    assert [m["content"] for m in r2["mensajes"]] == ["m2", "m1"]
    r3 = client.get(
        f"/v1/sessions/{sid}/messages?limit=2&before={r2['siguiente']}", headers=h_marta
    ).json()
    assert [m["content"] for m in r3["mensajes"]] == ["m0"]
    assert r3["siguiente"] is None


def test_messages_the_person_did_not_write_are_hidden_but_paging_holds(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore
) -> None:
    """A scheduler prompt or a [bg-N] stays in the history (agent context) but the app
    does not list it as the user's; the cursor still walks the whole history."""
    from inaki.shared.message import MessageOrigin

    sid = _create(client, h_marta)["session_id"]

    async def seed() -> None:
        await history.append("dev", Message(role=Role.USER, content="hi"), "gateway", sid)
        await history.append(
            "dev",
            Message(role=Role.USER, content="daily routine", origin=MessageOrigin.SCHEDULER),
            "gateway",
            sid,
        )
        await history.append("dev", Message(role=Role.ASSISTANT, content="summary"), "gateway", sid)

    asyncio.run(seed())

    r = client.get(f"/v1/sessions/{sid}/messages?limit=2", headers=h_marta).json()
    assert [m["content"] for m in r["mensajes"]] == ["summary"]
    assert r["siguiente"] is not None
    r2 = client.get(
        f"/v1/sessions/{sid}/messages?limit=2&before={r['siguiente']}", headers=h_marta
    ).json()
    assert [m["content"] for m in r2["mensajes"]] == ["hi"]


def test_limit_is_capped_at_100_and_default_is_50(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore
) -> None:
    sid = _create(client, h_marta)["session_id"]
    asyncio.run(_populate(history, "dev", sid, 120))

    default_value = client.get(f"/v1/sessions/{sid}/messages", headers=h_marta).json()
    huge = client.get(f"/v1/sessions/{sid}/messages?limit=5000", headers=h_marta).json()

    assert len(default_value["mensajes"]) == 50
    assert len(huge["mensajes"]) == 100
    assert client.get(f"/v1/sessions/{sid}/messages?limit=0", headers=h_marta).status_code == 422


def test_history_includes_protocol_trail_and_does_not_mix_sessions(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore
) -> None:
    sid = _create(client, h_marta)["session_id"]
    other = _create(client, h_marta)["session_id"]

    async def _load() -> None:
        await history.append(
            "dev",
            Message(
                role=Role.ASSISTANT,
                content="",
                tool_calls=[{"id": "c1", "function": {"name": "x", "arguments": "{}"}}],
            ),
            "gateway",
            sid,
        )
        await history.append(
            "dev", Message(role=Role.TOOL, content="ok", tool_call_id="c1"), "gateway", sid
        )
        await history.append("dev", Message(role=Role.USER, content="otra"), "gateway", other)

    asyncio.run(_load())

    messages = client.get(f"/v1/sessions/{sid}/messages", headers=h_marta).json()["mensajes"]

    assert [m["role"] for m in messages] == ["tool", "assistant"]
    assert messages[0]["tool_call_id"] == "c1"
    assert messages[1]["tool_calls"][0]["id"] == "c1"
    assert "tool_calls" not in messages[0]


def test_inbox_and_persistent_read_their_own_history(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore
) -> None:
    inbox = next(
        s
        for s in client.get("/v1/sessions", headers=h_marta).json()["sesiones"]
        if s["tipo"] == "bandeja" and s["agent_id"] == "ana"
    )
    asyncio.run(_populate(history, "ana", inbox["session_id"], 1))

    r = client.get(f"/v1/sessions/{inbox['session_id']}/messages", headers=h_marta).json()

    assert [m["content"] for m in r["mensajes"]] == ["m0"]


def _publish_messages(client: TestClient, user: str, sid: str, n: int) -> list[int]:
    hub: EventHub = client.app.state.hub  # type: ignore[attr-defined]

    async def _all() -> list[int]:
        return [
            int(
                await hub.publish(  # type: ignore[arg-type]
                    user, "message.created", {"session_id": sid, "message": {"n": i}}, True
                )
            )
            for i in range(n)
        ]

    return asyncio.run(_all())


def test_unread_counts_message_created_after_cursor(
    client: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _create(client, h_marta)["session_id"]
    other = _create(client, h_marta)["session_id"]
    seqs = _publish_messages(client, "marta", sid, 3)
    _publish_messages(client, "marta", other, 1)

    def unread_items() -> dict[str, int]:
        items = client.get("/v1/sessions", headers=h_marta).json()["sesiones"]
        return {s["session_id"]: s["no_leidos"] for s in items}

    assert unread_items()[sid] == 3 and unread_items()[other] == 1

    r = client.post(f"/v1/sessions/{sid}/read", json={"seq": seqs[1]}, headers=h_marta)

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "no_leidos": 1}
    assert unread_items()[sid] == 1 and unread_items()[other] == 1
    last = _events(client, "marta")[-1]
    assert last.kind == "unread.changed"
    assert last.payload == {"session_id": sid, "no_leidos": 1}


def test_read_cursor_never_goes_back(client: TestClient, h_marta: dict[str, str]) -> None:
    sid = _create(client, h_marta)["session_id"]
    seqs = _publish_messages(client, "marta", sid, 3)
    client.post(f"/v1/sessions/{sid}/read", json={"seq": seqs[2]}, headers=h_marta)

    r = client.post(f"/v1/sessions/{sid}/read", json={"seq": seqs[0]}, headers=h_marta)

    assert r.status_code == 200
    assert r.json()["no_leidos"] == 0


def test_unread_are_per_user(
    client: TestClient, h_marta: dict[str, str], h_luis: dict[str, str]
) -> None:
    sid = _create(client, h_marta)["session_id"]
    _publish_messages(client, "luis", sid, 2)  # eventos de OTRO usuario con ese session_id

    items = client.get("/v1/sessions", headers=h_marta).json()["sesiones"]

    assert next(s for s in items if s["session_id"] == sid)["no_leidos"] == 0


def test_get_events_responds_with_sse_headers(
    make_client: Callable[..., TestClient], h_marta: dict[str, str]
) -> None:
    client = make_client()
    asyncio.run(client.app.state.hub.close())  # type: ignore[attr-defined]  # el flujo termina enseguida: no cuelga el test

    with client.stream("GET", "/v1/events", headers=h_marta) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["cache-control"] == "no-cache"
        assert r.headers["x-accel-buffering"] == "no"


@pytest.mark.parametrize("header", ["abc", "-3", ""])
def test_invalid_last_event_id_in_route_requests_resync(
    client: TestClient, h_marta: dict[str, str], header: str
) -> None:
    hub = client.app.state.hub  # type: ignore[attr-defined]

    calls: list[dict] = []
    original = hub.open_stream

    def spy(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        calls.append(dict(kwargs))
        return original(*args, **kwargs)

    hub.open_stream = spy
    asyncio.run(hub.close())
    with client.stream("GET", "/v1/events", headers={**h_marta, "Last-Event-ID": header}):
        pass
    assert calls[-1].get("resync") is True


def test_absent_or_valid_last_event_id_does_not_request_resync(
    client: TestClient, h_marta: dict[str, str]
) -> None:
    hub = client.app.state.hub  # type: ignore[attr-defined]
    calls: list[dict] = []
    original = hub.open_stream

    def spy(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        calls.append(dict(kwargs))
        return original(*args, **kwargs)

    hub.open_stream = spy
    asyncio.run(hub.close())
    with client.stream("GET", "/v1/events", headers=h_marta):
        pass
    with client.stream("GET", "/v1/events", headers={**h_marta, "Last-Event-ID": "7"}):
        pass
    assert [c.get("resync", False) for c in calls] == [False, False]


# --- marcar como no leída -----------------------------------------------------------


def _unread_of(client: TestClient, headers: dict[str, str], sid: str) -> int:
    items = client.get("/v1/sessions", headers=headers).json()["sesiones"]
    return next(s for s in items if s["session_id"] == sid)["no_leidos"]


def test_mark_unread_one_session_a_day_counts_one_and_notifies(
    client: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _create(client, h_marta)["session_id"]

    r = client.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_marta)

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "no_leidos": 1}
    last = _events(client, "marta")[-1]
    assert last.kind == "unread.changed"
    assert last.payload == {"session_id": sid, "no_leidos": 1}
    assert _unread_of(client, h_marta, sid) == 1


def test_mark_unread_is_idempotent_and_does_not_cover_real_ones(
    client: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _create(client, h_marta)["session_id"]
    _publish_messages(client, "marta", sid, 3)

    client.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_marta)
    r = client.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_marta)

    assert r.json()["no_leidos"] == 3


def test_mark_read_clears_mark_and_moves_cursor_to_end(
    client: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _create(client, h_marta)["session_id"]
    other = _create(client, h_marta)["session_id"]
    _publish_messages(client, "marta", sid, 2)
    _publish_messages(client, "marta", other, 1)
    client.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_marta)

    r = client.put(f"/v1/sessions/{sid}/unread", json={"no_leida": False}, headers=h_marta)
    r2 = client.put(f"/v1/sessions/{sid}/unread", json={"no_leida": False}, headers=h_marta)

    assert r.json() == {"session_id": sid, "no_leidos": 0}
    assert r2.json()["no_leidos"] == 0
    assert _unread_of(client, h_marta, other) == 1
    _publish_messages(client, "marta", sid, 1)
    assert _unread_of(client, h_marta, sid) == 1


def test_reading_with_cursor_removes_mark(client: TestClient, h_marta: dict[str, str]) -> None:
    sid = _create(client, h_marta)["session_id"]
    seqs = _publish_messages(client, "marta", sid, 1)
    client.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_marta)

    r = client.post(f"/v1/sessions/{sid}/read", json={"seq": seqs[0]}, headers=h_marta)

    assert r.json()["no_leidos"] == 0


def test_mark_is_per_user_and_404_for_foreign_session(
    client: TestClient, h_marta: dict[str, str], h_luis: dict[str, str]
) -> None:
    sid = _create(client, h_marta)["session_id"]

    r = client.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_luis)
    missing = client.put("/v1/sessions/nope/unread", json={"no_leida": True}, headers=h_marta)
    bad = client.put(f"/v1/sessions/{sid}/unread", json={}, headers=h_marta)

    assert r.status_code == 404 and missing.status_code == 404
    assert bad.status_code == 422
    assert _unread_of(client, h_marta, sid) == 0
