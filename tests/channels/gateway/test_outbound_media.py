"""Salidas con media del canal gateway: ``GatewayChannelOutbound.send`` con ``sources``.

Un recordatorio, un ``channel_send`` o un ``bg-N`` pueden mandar fotos, audios, vídeos,
ficheros o álbumes. Cada fuente se COPIA al almacén del usuario (``file_id`` nuevo) y el
evento ``message.created`` lleva ``adjuntos`` con lo que la app necesita para bajarla.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from inaki.channels.gateway.delivery import ProactiveDelivery
from inaki.channels.gateway.files import FileStore, SqliteFiles
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.outbound import GatewayChannelOutbound
from inaki.channels.gateway.service import SessionService
from inaki.channels.gateway.sessions import PERSISTENT_TYPE, SqliteSessions
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.channel_context import ChannelContext, TurnScope
from inaki.shared.message import Role
from inaki.tools.builtin.send_file import SendFileTool
from tests.channels.gateway.conftest import fake_agent, link_async
from tests.conftest import FakeIdentityGate

MARTA = ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@dataclass
class Env:
    outbound: GatewayChannelOutbound
    files: SqliteFiles
    sessions: SqliteSessions
    history: SQLiteHistoryStore
    events: list[tuple[str, dict[str, Any]]]
    workspace: Path
    tmp: Path
    session_id: str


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
    files = SqliteFiles(tmp_path / "gateway.db")
    workspace = tmp_path / "ws"
    delivery = ProactiveDelivery(
        sessions=sessions,
        service=SessionService(sessions, hub),
        hub=hub,
        store=store,
        identity_gate=fake_identity_gate,
        agents={"dev": fake_agent("dev", history, workspace=workspace)},  # type: ignore[dict-item]
        file_store=FileStore(files),
    )
    outbound = GatewayChannelOutbound(
        get_delivery=lambda: delivery, history=history, agent_id="dev"
    )
    session = await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW)
    return Env(outbound, files, sessions, history, events, workspace, tmp_path, session.session_id)


def _source(e: Env, name: str, data: bytes) -> Path:
    path = e.tmp / "origen" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data)
    return path


def _created(e: Env) -> dict[str, Any]:
    (payload,) = [p for t, p in e.events if t == "message.created"]
    return payload["message"]


def test_declares_all_kinds(env: Env) -> None:
    assert env.outbound.capabilities() == {
        OutboundKind.TEXT,
        OutboundKind.PHOTO,
        OutboundKind.AUDIO,
        OutboundKind.VOICE,
        OutboundKind.VIDEO,
        OutboundKind.FILE,
        OutboundKind.ALBUM,
    }


async def test_photo_is_copied_to_store_and_announced_with_attachments(env: Env) -> None:
    source = _source(env, "grafico.png", b"\x89PNG-datos")

    await env.outbound.send(
        chat_id=f"marta/{env.session_id}",
        kind=OutboundKind.PHOTO,
        sources=[source],
        caption="el gráfico de hoy",
    )

    message = _created(env)
    (attachment,) = message["adjuntos"]
    row = await env.files.get(attachment["file_id"])
    assert row is not None
    sha = hashlib.sha256(b"\x89PNG-datos").hexdigest()
    assert row.path == str((env.workspace / "gateway" / f"{sha}.png").resolve())
    assert Path(row.path).read_bytes() == b"\x89PNG-datos"
    assert source.exists()  # se copia, no se mueve
    assert (row.user_id, row.session_id, row.agent_id) == ("marta", env.session_id, "dev")
    assert attachment == {
        "file_id": row.file_id,
        "nombre": "grafico.png",
        "mime": "image/png",
        "tamano": len(b"\x89PNG-datos"),
        "origen": "agente",
    }
    expected = f"@photo grafico.png (image/png) at {row.path}\n@caption: el gráfico de hoy"
    # hacia la app la ruta del servidor sale como ``file:<file_id>``; ``history.db`` la conserva
    assert message["content"] == (
        f"@photo grafico.png (image/png) at file:{row.file_id}\n@caption: el gráfico de hoy"
    )
    assert message["role"] == "assistant"
    page = await env.history.load_page("dev", "gateway", env.session_id, None, 10)
    assert [(m.role, m.content) for _, m in page] == [(Role.ASSISTANT, expected)]
    assert message["id"] == page[0][0]
    assert row.message_id == message["id"]  # la asociación se guarda al escribir


async def test_media_is_written_to_history_even_with_record_history_false(
    env: Env,
) -> None:
    """In the gateway the history row IS the delivery (the app reads the session from it),
    not a trace of it: ``send_file`` passes ``record_history=False`` when the tool loop owns
    the trace, and the file must not vanish from the chat when the app reloads."""
    source = _source(env, "nota.ogg", b"OggS")

    await env.outbound.send(
        chat_id=f"marta/{env.session_id}",
        kind=OutboundKind.AUDIO,
        sources=[source],
        record_history=False,
    )

    message = _created(env)
    (attachment,) = message["adjuntos"]
    assert attachment["mime"].startswith("audio/")
    row = await env.files.get(attachment["file_id"])
    assert row is not None
    page = await env.history.load_page("dev", "gateway", env.session_id, None, 10)
    expected = f"@audio nota.ogg ({row.mime}) at {row.path}"
    assert [(m.role, m.content) for _, m in page] == [(Role.ASSISTANT, expected)]
    assert message["id"] == page[0][0]
    assert row.message_id == message["id"]


async def test_voice_is_announced_as_audio(env: Env) -> None:
    source = _source(env, "nota.ogg", b"OggS")

    await env.outbound.send(
        chat_id=f"marta/{env.session_id}", kind=OutboundKind.VOICE, sources=[source]
    )

    content = _created(env)["content"]
    assert content.startswith("@audio nota.ogg (audio/ogg) at ")


async def test_file_and_video(env: Env) -> None:
    pdf = _source(env, "informe.pdf", b"%PDF")
    mp4 = _source(env, "clip.mp4", b"ftyp")

    await env.outbound.send(
        chat_id=f"marta/{env.session_id}", kind=OutboundKind.FILE, sources=[pdf]
    )
    await env.outbound.send(
        chat_id=f"marta/{env.session_id}", kind=OutboundKind.VIDEO, sources=[mp4]
    )

    contents = [p["message"]["content"] for t, p in env.events if t == "message.created"]
    assert contents[0].startswith("@file informe.pdf (application/pdf) at ")
    assert contents[1].startswith("@video clip.mp4 (video/mp4) at ")
    assert "@caption" not in contents[0]


async def test_album_carries_all_sources(env: Env) -> None:
    a = _source(env, "a.jpg", b"jpg-a")
    b = _source(env, "b.jpg", b"jpg-b")

    await env.outbound.send(
        chat_id=f"marta/{env.session_id}",
        kind=OutboundKind.ALBUM,
        sources=[a, b],
        caption="las dos",
    )

    message = _created(env)
    assert [x["nombre"] for x in message["adjuntos"]] == ["a.jpg", "b.jpg"]
    rows = [await env.files.get(x["file_id"]) for x in message["adjuntos"]]
    assert message["content"] == (
        "@album (2 items):\n"
        f"@photo a.jpg (image/jpeg) at file:{rows[0].file_id}\n"  # type: ignore[union-attr]
        f"@photo b.jpg (image/jpeg) at file:{rows[1].file_id}\n"  # type: ignore[union-attr]
        "@caption: las dos"
    )


async def test_each_send_has_its_own_file_id_even_if_content_is_the_same(
    env: Env,
) -> None:
    source = _source(env, "a.png", b"igual")

    for _ in range(2):
        await env.outbound.send(
            chat_id=f"marta/{env.session_id}", kind=OutboundKind.PHOTO, sources=[source]
        )

    ids = [p["message"]["adjuntos"][0]["file_id"] for t, p in env.events if t == "message.created"]
    assert len(set(ids)) == 2


@pytest.mark.parametrize(
    ("kind", "kwargs", "error"),
    [
        (OutboundKind.TEXT, {"text": "  "}, ValueError),
        (OutboundKind.PHOTO, {}, ValueError),
        (OutboundKind.FILE, {"sources": []}, ValueError),
        (OutboundKind.ALBUM, {"sources": []}, ValueError),
        (OutboundKind.PHOTO, {"sources": ["a", "b"]}, ValueError),
        (OutboundKind.PHOTO, {"sources": ["no-existe.png"]}, FileNotFoundError),
        (OutboundKind.ALBUM, {"sources": ["no-existe.png"]}, FileNotFoundError),
    ],
)
async def test_contract_preconditions(
    env: Env, kind: OutboundKind, kwargs: dict[str, Any], error: type[Exception]
) -> None:
    kwargs = dict(kwargs)
    if "sources" in kwargs and len(kwargs["sources"]) == 2:
        kwargs["sources"] = [_source(env, "a.png", b"1"), _source(env, "b.png", b"2")]
    elif kwargs.get("sources") == ["no-existe.png"]:
        kwargs["sources"] = [env.tmp / "no-existe.png"]

    with pytest.raises(error):
        await env.outbound.send(chat_id=f"marta/{env.session_id}", kind=kind, **kwargs)

    assert env.events == []


async def test_send_file_tool_delivers_through_the_real_outbound(env: Env) -> None:
    """The tool -> ``GatewayChannelOutbound`` -> ``ProactiveDelivery`` chain, end to end."""
    env.workspace.mkdir(exist_ok=True)
    (env.workspace / "informe.pdf").write_bytes(b"%PDF-datos")
    registry = ChannelOutboundRegistry()
    registry.register(env.outbound)
    ctx = ChannelContext(
        channel_type="gateway",
        user_id="marta",
        chat_id=env.session_id,
        reply_to=f"marta/{env.session_id}",
    )
    tool = SendFileTool(
        registry=registry,
        workspace=env.workspace,
        containment="strict",
        get_channel_context=lambda: ctx,
    )

    result = await tool.execute(content_type="file", filename="informe.pdf", caption="para ti")

    assert result.success is True
    (attachment,) = _created(env)["adjuntos"]
    assert attachment["nombre"] == "informe.pdf"
    assert attachment["tamano"] == len(b"%PDF-datos")
    row = await env.files.get(attachment["file_id"])
    assert row is not None
    assert (row.user_id, row.session_id, row.agent_id) == ("marta", env.session_id, "dev")
    page = await env.history.load_page("dev", "gateway", env.session_id, None, 10)
    assert len(page) == 1 and page[0][1].role is Role.ASSISTANT


async def test_send_file_from_a_turn_without_sender_lands_in_its_session(env: Env) -> None:
    """A scheduled ``agent_send`` runs with ctx=None and the bare session as its history
    scope (what ``history_scope(output_channel)`` returns): the file reaches that session
    of its owner, not the Inbox."""
    env.workspace.mkdir(exist_ok=True)
    (env.workspace / "informe.pdf").write_bytes(b"%PDF-datos")
    registry = ChannelOutboundRegistry()
    registry.register(env.outbound)
    tool = SendFileTool(
        registry=registry,
        workspace=env.workspace,
        containment="strict",
        get_channel_context=lambda: None,
        get_turn_scope=lambda: TurnScope("gateway", env.session_id),
    )

    result = await tool.execute(content_type="file", filename="informe.pdf")

    assert result.success is True
    (attachment,) = _created(env)["adjuntos"]
    row = await env.files.get(attachment["file_id"])
    assert row is not None
    assert (row.user_id, row.session_id, row.agent_id) == ("marta", env.session_id, "dev")


async def test_agent_delivered_image_announces_dimensions_in_the_sse_payload(env: Env) -> None:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (30, 50)).save(buffer, "PNG")
    source = _source(env, "grafico.png", buffer.getvalue())

    await env.outbound.send(
        chat_id=f"marta/{env.session_id}", kind=OutboundKind.PHOTO, sources=[source]
    )

    (attachment,) = _created(env)["adjuntos"]
    assert attachment["ancho"] == 30 and attachment["alto"] == 50
    assert set(attachment) == {"file_id", "nombre", "mime", "tamano", "ancho", "alto", "origen"}
