"""Destinos proactivos del canal gateway: ``GatewayChannelOutbound`` + ``ProactiveDelivery``.

Un recordatorio, un ``channel_send`` o un ``bg-N`` llegan por ``send(chat_id=...)``:
``"<usuario>/<sesion>"`` (esa sesión), ``"<usuario>"`` (la Bandeja del agente) o, para
``bg-N``, la ``session_id`` pelada.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from inaki.channels.gateway.delivery import LOST_SESSION_NOTE, ProactiveDelivery
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.outbound import GatewayChannelOutbound
from inaki.channels.gateway.service import SessionService
from inaki.channels.gateway.sessions import INBOX_TYPE, PERSISTENT_TYPE, SqliteSessions
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.message import Role
from tests.channels.gateway.conftest import fake_agent, link_async
from tests.conftest import FakeIdentityGate

MARTA = ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)
LUIS = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@dataclass
class Env:
    outbound: GatewayChannelOutbound
    delivery: ProactiveDelivery
    sessions: SqliteSessions
    history: SQLiteHistoryStore
    events: list[tuple[str, dict[str, Any]]]
    hub: EventHub


@pytest.fixture
async def env(
    tmp_path: Path, fake_identity_gate: FakeIdentityGate, history: SQLiteHistoryStore
) -> Env:
    store = SqliteDevices(tmp_path / "gateway.db")
    sessions = SqliteSessions(tmp_path / "gateway.db")
    hub = EventHub(sessions, retention_hours=72)
    events: list[tuple[str, dict[str, Any]]] = []
    original = hub.publish

    async def spy_on(user_id: str, kind: str, payload: dict[str, Any], durable: bool = False):
        events.append((kind, payload))
        return await original(user_id, kind, payload, durable)  # type: ignore[call-overload]

    hub.publish = spy_on  # type: ignore[method-assign,assignment]
    await link_async(store, fake_identity_gate, MARTA, "dev-m", "t1")
    await link_async(store, fake_identity_gate, LUIS, "dev-l", "t2")
    delivery = ProactiveDelivery(
        sessions=sessions,
        service=SessionService(sessions, hub),
        hub=hub,
        store=store,
        identity_gate=fake_identity_gate,
        agents={
            "dev": fake_agent("dev", history),  # type: ignore[dict-item]
            "ana": fake_agent("ana", history),  # type: ignore[dict-item]
        },
    )
    outbound = GatewayChannelOutbound(
        get_delivery=lambda: delivery, history=history, agent_id="dev"
    )
    return Env(outbound, delivery, sessions, history, events, hub)


async def _text(e: Env, chat_id: str, text: str = "recordatorio", **kw: Any) -> None:
    await e.outbound.send(chat_id=chat_id, kind=OutboundKind.TEXT, text=text, **kw)


async def _persistent(e: Env, user: str = "marta", agent: str = "dev"):
    return await e.sessions.create(user, agent, PERSISTENT_TYPE, None, NOW)


def test_declares_text_and_does_not_show_thinking(env: Env) -> None:
    assert env.outbound.channel_name == "gateway"
    assert env.outbound.shows_thinking is False
    assert env.outbound.capabilities() == set(OutboundKind)


async def test_user_slash_session_delivers_to_that_session(env: Env) -> None:
    session = await _persistent(env)

    await _text(env, f"marta/{session.session_id}", "tomá la pastilla")

    (kind, payload) = env.events[-2]
    assert kind == "message.created"
    assert payload["session_id"] == session.session_id
    assert payload["message"]["role"] == "assistant"
    assert payload["message"]["content"] == "tomá la pastilla"
    page = await env.history.load_page("dev", "gateway", session.session_id, None, 10)
    assert [(m.role, m.content) for _, m in page] == [(Role.ASSISTANT, "tomá la pastilla")]
    assert payload["message"]["id"] == page[0][0]


async def test_bare_user_delivers_to_agent_inbox(env: Env) -> None:
    await _text(env, "marta", "buen día")

    inbox, _ = await env.sessions.ensure_inbox("marta", "dev", NOW)
    assert inbox.kind == INBOX_TYPE
    messages = [p for t, p in env.events if t == "message.created"]
    assert [m["session_id"] for m in messages] == [inbox.session_id]
    page = await env.history.load_page("dev", "gateway", inbox.session_id, None, 10)
    assert [m.content for _, m in page] == ["buen día"]


async def test_first_delivers_creates_inbox_and_announces(env: Env) -> None:
    await _text(env, "marta")

    assert [t for t, _ in env.events] == ["session.created", "message.created", "session.updated"]


@pytest.mark.parametrize("variant", ["borrada", "ajena", "de_otro_agente"])
async def test_session_that_invalid_falls_back_in_inbox_with_note(env: Env, variant: str) -> None:
    if variant == "borrada":
        target = "marta/00000000000000deadbeef"
    elif variant == "ajena":
        target = f"marta/{(await _persistent(env, 'luis')).session_id}"
    else:
        target = f"marta/{(await _persistent(env, 'marta', 'ana')).session_id}"

    await _text(env, target, "aviso")

    inbox, _ = await env.sessions.ensure_inbox("marta", "dev", NOW)
    (message,) = [p for t, p in env.events if t == "message.created"]
    assert message["session_id"] == inbox.session_id
    assert message["message"]["content"] == f"{LOST_SESSION_NOTE}\n\naviso"
    page = await env.history.load_page("dev", "gateway", inbox.session_id, None, 10)
    assert page[0][1].content == f"{LOST_SESSION_NOTE}\n\naviso"


async def test_bare_session_id_of_bg_n_returns_to_its_session(env: Env) -> None:
    session = await _persistent(env)

    await _text(env, session.session_id, "[bg-1] listo", record_history=False)

    (message,) = [p for t, p in env.events if t == "message.created"]
    assert message["session_id"] == session.session_id
    assert message["message"]["content"] == "[bg-1] listo"


async def test_bare_deleted_session_id_falls_to_owner_inbox(
    env: Env,
) -> None:
    from inaki.shared.identity import USER_CHANNEL, IdentityScope

    deleted = "00000000000000deadbeef"  # sin fila en gateway.db, pero con su identidad
    await env.history.save_identity(
        "dev", IdentityScope("gateway", deleted), IdentityScope(USER_CHANNEL, "marta")
    )

    await _text(env, deleted, "[bg-1] listo", record_history=False)

    inbox, _ = await env.sessions.ensure_inbox("marta", "dev", NOW)
    (message,) = [p for t, p in env.events if t == "message.created"]
    assert message["session_id"] == inbox.session_id
    assert message["message"]["content"] == f"{LOST_SESSION_NOTE}\n\n[bg-1] listo"


async def test_bg_n_to_deleted_session_stays_in_inbox_and_cleans_dead_scope(
    env: Env,
) -> None:
    from inaki.shared.identity import USER_CHANNEL, IdentityScope
    from inaki.shared.message import Message

    deleted = "00000000000000deadbeef"
    await env.history.save_identity(
        "dev", IdentityScope("gateway", deleted), IdentityScope(USER_CHANNEL, "marta")
    )
    # El turno de entrega del bg-N persiste su rastro bajo el scope de la sesión borrada.
    for role, text in ((Role.USER, "[bg-1] resultado"), (Role.ASSISTANT, "[bg-1] listo")):
        await env.history.append("dev", Message(role=role, content=text), "gateway", deleted)

    await _text(env, deleted, "[bg-1] listo", record_history=False)

    assert await env.history.load_page("dev", "gateway", deleted, None, 10) == []
    inbox, _ = await env.sessions.ensure_inbox("marta", "dev", NOW)
    page = await env.history.load_page("dev", "gateway", inbox.session_id, None, 10)
    content = f"{LOST_SESSION_NOTE}\n\n[bg-1] listo"
    assert [(m.role, m.content) for _, m in page] == [(Role.ASSISTANT, content)]
    (message,) = [p for t, p in env.events if t == "message.created"]
    assert message["message"]["id"] == page[0][0]
    # El dueño sigue recuperable para la próxima entrega de esa sesión.
    assert await env.history.load_identity("dev", "gateway", deleted) is not None


async def test_history_chat_id_resolves_target_to_its_session(env: Env) -> None:
    """The history scope of a target is the session the delivery lands in: the turn of an
    ``agent_send`` persists there, so the announced message carries its row id."""
    session = await _persistent(env)
    inbox, _ = await env.sessions.ensure_inbox("marta", "dev", NOW)

    assert await env.outbound.history_chat_id(f"marta/{session.session_id}") == session.session_id
    assert await env.outbound.history_chat_id(session.session_id) == session.session_id
    assert await env.outbound.history_chat_id("marta") == inbox.session_id


async def test_turn_persisted_in_history_chat_id_is_announced_with_its_row(env: Env) -> None:
    from inaki.shared.message import Message

    session = await _persistent(env)
    target = f"marta/{session.session_id}"
    scope = await env.outbound.history_chat_id(target)
    await env.history.append("dev", Message(role=Role.ASSISTANT, content="hecho"), "gateway", scope)

    await _text(env, target, "hecho", record_history=False)

    (message,) = [p for t, p in env.events if t == "message.created"]
    page = await env.history.load_page("dev", "gateway", session.session_id, None, 10)
    assert message["message"]["id"] == page[0][0]


async def test_history_chat_id_of_invalid_target_is_error(env: Env) -> None:
    with pytest.raises(ValueError):
        await env.outbound.history_chat_id("nadie/00000000000000deadbeef")


async def test_target_with_session_other_user_does_not_touch_its_history(
    env: Env,
) -> None:
    from inaki.shared.message import Message

    other_one = await _persistent(env, user="luis")
    await env.history.append(
        "dev", Message(role=Role.USER, content="de luis"), "gateway", other_one.session_id
    )

    await _text(env, f"marta/{other_one.session_id}", "x", record_history=False)

    page = await env.history.load_page("dev", "gateway", other_one.session_id, None, 10)
    assert [m.content for _, m in page] == ["de luis"]


async def test_bare_session_id_without_identity_is_still_an_error(
    env: Env,
) -> None:
    with pytest.raises(ValueError, match="00000000000000deadbeef"):
        await _text(env, "00000000000000deadbeef", "x", record_history=False)
    assert env.events == []


async def test_record_history_false_does_not_write_history_db(env: Env) -> None:
    session = await _persistent(env)

    await _text(env, f"marta/{session.session_id}", "x", record_history=False)

    assert [t for t, _ in env.events] == ["message.created", "session.updated"]
    assert await env.history.load_page("dev", "gateway", session.session_id, None, 10) == []


async def test_record_history_false_looks_up_id_row_that_persisted_other(
    env: Env,
) -> None:
    from inaki.shared.message import Message

    session = await _persistent(env)
    row = await env.history.append(
        "dev", Message(role=Role.ASSISTANT, content="ya persistido"), "gateway", session.session_id
    )

    await _text(env, f"marta/{session.session_id}", "ya persistido", record_history=False)

    assert env.events[-2][1]["message"]["id"] == row


async def test_delivers_updates_session(env: Env) -> None:
    session = await _persistent(env)

    await _text(env, f"marta/{session.session_id}")

    after = await env.sessions.get("marta", session.session_id)
    assert after is not None and after.updated > session.updated


async def test_delivered_message_announces_session_with_date_and_unread(env: Env) -> None:
    """Sin este aviso la app solo veía el mensaje: la lista quedaba con la fecha vieja, sin
    negrita ni contador, hasta pedir ``GET /v1/sessions`` (también tras reconectar)."""
    session = await _persistent(env)

    await _text(env, f"marta/{session.session_id}", "uno")
    await _text(env, f"marta/{session.session_id}", "dos")

    kinds = [t for t, _ in env.events]
    assert kinds == ["message.created", "session.updated", "message.created", "session.updated"]
    first, second = [p["session"] for t, p in env.events if t == "session.updated"]
    after = await env.sessions.get("marta", session.session_id)
    assert after is not None
    assert second["session_id"] == session.session_id
    assert second["actualizada"] == after.updated.isoformat()
    assert second["actualizada"] > session.updated.isoformat()
    assert (first["no_leidos"], second["no_leidos"]) == (1, 2)
    # Durable: un reconectado con ``Last-Event-ID`` lo recupera.
    saved = await env.sessions.events_since("marta", 0)
    assert [e.kind for e in saved] == kinds


async def test_user_without_device_gateway_is_error_plaintext(env: Env) -> None:
    with pytest.raises(ValueError, match="fantasma"):
        await _text(env, "fantasma")
    assert env.events == []


async def test_user_without_permission_over_agent_is_error_plaintext(env: Env) -> None:
    session = await _persistent(env, "luis", "ana")
    luis_en_ana = GatewayChannelOutbound(
        get_delivery=lambda: env.delivery, history=env.history, agent_id="ana"
    )

    for target in ("luis", f"luis/{session.session_id}"):
        with pytest.raises(ValueError, match="luis"):
            await luis_en_ana.send(chat_id=target, kind=OutboundKind.TEXT, text="x")
    assert env.events == []


async def test_agent_that_does_not_declare_channel_is_error_plaintext(env: Env) -> None:
    other = GatewayChannelOutbound(
        get_delivery=lambda: env.delivery, history=env.history, agent_id="zeta"
    )
    with pytest.raises(ValueError, match="zeta"):
        await other.send(chat_id="marta", kind=OutboundKind.TEXT, text="x")


async def test_chat_id_empty_or_malformed(env: Env) -> None:
    for bad in ("", "  ", "/", "marta/"):
        with pytest.raises(ValueError):
            await _text(env, bad)


async def test_text_empty_and_media_without_sources_or_nonexistent(env: Env) -> None:
    with pytest.raises(ValueError, match="texto"):
        await _text(env, "marta", "   ")
    with pytest.raises(ValueError, match="photo"):
        await env.outbound.send(chat_id="marta", kind=OutboundKind.PHOTO)
    with pytest.raises(FileNotFoundError):
        await env.outbound.send(chat_id="marta", kind=OutboundKind.PHOTO, sources=[Path("/x.png")])


async def test_channel_not_available_is_runtime_error(env: Env, history) -> None:
    no_channel = GatewayChannelOutbound(get_delivery=lambda: None, history=history, agent_id="dev")
    with pytest.raises(RuntimeError, match="gateway"):
        await no_channel.send(chat_id="marta", kind=OutboundKind.TEXT, text="x")


# -- secretos (tokens de registro) ----------------------------------------------------


def _connected(e: Env, monkeypatch: pytest.MonkeyPatch, *devices: str) -> None:
    monkeypatch.setattr(e.hub, "connected_devices", lambda user_id: list(devices))


async def test_secret_is_announced_live_and_leaves_no_trace(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await _persistent(env)
    _connected(env, monkeypatch, "dev-m")

    await _text(env, session.session_id, "ABCD-EFGH", record_history=False, secret=True)

    assert env.events == [
        ("secret.notice", {"session_id": session.session_id, "text": "ABCD-EFGH"})
    ]
    assert await env.sessions.events_since("marta", 0) == []
    assert await env.history.load_page("dev", "gateway", session.session_id, None, 10) == []


async def test_secret_without_connected_device_fails(env: Env) -> None:
    session = await _persistent(env)

    with pytest.raises(RuntimeError, match="conectado"):
        await _text(env, session.session_id, "ABCD-EFGH", record_history=False, secret=True)

    assert env.events == []


async def test_secret_is_not_diverted_to_the_inbox(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _connected(env, monkeypatch, "dev-m")

    with pytest.raises(ValueError, match="ya no existe"):
        await _text(
            env, "marta/00000000000000deadbeef", "ABCD-EFGH", record_history=False, secret=True
        )

    assert "secret.notice" not in [t for t, _ in env.events]
    assert "message.created" not in [t for t, _ in env.events]
