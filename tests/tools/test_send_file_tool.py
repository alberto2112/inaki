"""SendFileTool: the channel-agnostic "send this file to the chat of the current turn" tool."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.channels.telegram.tools.send_to_telegram_tool import SendToTelegramTool
from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.shared.channel_context import ChannelContext, TurnScope
from inaki.tools.builtin.send_file import SendFileTool

MB = 1024 * 1024


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _adapter(name: str, kinds: set[OutboundKind] | None = None) -> MagicMock:
    adapter = MagicMock()
    adapter.channel_name = name
    adapter.capabilities.return_value = set(OutboundKind) if kinds is None else kinds
    adapter.send = AsyncMock()
    return adapter


def _tool(
    workspace: Path,
    *,
    ctx: ChannelContext | None,
    adapters: list[MagicMock] | None = None,
    tool_calls_persisted: bool = False,
    max_bytes: dict[str, int] | None = None,
    scope: TurnScope | None = None,
) -> tuple[SendFileTool, ChannelOutboundRegistry]:
    registry = ChannelOutboundRegistry()
    for adapter in adapters if adapters is not None else [_adapter("gateway")]:
        registry.register(adapter)
    tool = SendFileTool(
        registry=registry,
        workspace=workspace,
        containment="strict",
        get_channel_context=lambda: ctx,
        get_turn_scope=lambda: scope,
        tool_calls_persisted=tool_calls_persisted,
        max_bytes_by_channel=max_bytes or {},
    )
    return tool, registry


def _gateway_ctx(**overrides: object) -> ChannelContext:
    base: dict[str, object] = {
        "channel_type": "gateway",
        "user_id": "marta",
        "chat_id": "sess-1",
        "reply_to": "marta/sess-1",
    }
    base.update(overrides)
    return ChannelContext(**base)  # type: ignore[arg-type]


def _file(workspace: Path, name: str = "foto.jpg", data: bytes = b"\xff\xd8\xff") -> Path:
    p = workspace / name
    p.write_bytes(data)
    return p


def _out(result) -> dict:
    return json.loads(result.output)


def test_identity_of_the_tool() -> None:
    tool = SendFileTool.__dict__
    assert tool["name"] == "send_file"
    schema = tool["parameters_schema"]
    assert schema["required"] == ["content_type", "filename"]
    assert schema["properties"]["content_type"]["enum"] == [
        "photo",
        "audio",
        "voice",
        "video",
        "file",
        "album",
    ]
    assert "caption" in schema["properties"]
    assert tool["description"]


# --- gateway delivery ----------------------------------------------------------


async def test_gateway_delivers_to_reply_to_not_to_the_bare_session(workspace: Path) -> None:
    gateway = _adapter("gateway")
    photo = _file(workspace)
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    result = await tool.execute(content_type="photo", filename="foto.jpg", caption="mira")

    assert result.success is True
    assert result.error is None
    assert result.tool_name == "send_file"
    assert _out(result) == {
        "sent": True,
        "content_type": "photo",
        "count": 1,
        "channel": "gateway",
    }
    gateway.send.assert_awaited_once_with(
        chat_id="marta/sess-1",
        kind=OutboundKind.PHOTO,
        sources=[photo.resolve()],
        caption="mira",
        record_history=True,
    )


@pytest.mark.parametrize(
    ("content_type", "kind"),
    [
        ("photo", OutboundKind.PHOTO),
        ("audio", OutboundKind.AUDIO),
        ("voice", OutboundKind.VOICE),
        ("video", OutboundKind.VIDEO),
        ("file", OutboundKind.FILE),
    ],
)
async def test_each_single_content_type_maps_to_its_kind(
    workspace: Path, content_type: str, kind: OutboundKind
) -> None:
    gateway = _adapter("gateway")
    _file(workspace, "x.bin")
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    result = await tool.execute(content_type=content_type, filename="x.bin")

    assert result.success is True
    assert gateway.send.await_args.kwargs["kind"] is kind
    assert gateway.send.await_args.kwargs["caption"] is None


async def test_album_sends_every_path(workspace: Path) -> None:
    gateway = _adapter("gateway")
    a, b = _file(workspace, "a.jpg"), _file(workspace, "b.jpg")
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    result = await tool.execute(content_type="album", filename=["a.jpg", "b.jpg"])

    assert result.success is True
    assert _out(result)["count"] == 2
    kwargs = gateway.send.await_args.kwargs
    assert kwargs["kind"] is OutboundKind.ALBUM
    assert kwargs["sources"] == [a.resolve(), b.resolve()]


@pytest.mark.parametrize("persisted", [False, True])
async def test_record_history_is_the_negation_of_tool_calls_persisted(
    workspace: Path, persisted: bool
) -> None:
    gateway = _adapter("gateway")
    _file(workspace)
    tool, _ = _tool(
        workspace, ctx=_gateway_ctx(), adapters=[gateway], tool_calls_persisted=persisted
    )

    await tool.execute(content_type="photo", filename="foto.jpg")

    assert gateway.send.await_args.kwargs["record_history"] is (not persisted)


# --- telegram still works through send_file -------------------------------------


async def test_telegram_delivers_to_the_chat_id(workspace: Path) -> None:
    telegram = _adapter("telegram")
    doc = _file(workspace, "informe.pdf", b"%PDF")
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool, _ = _tool(workspace, ctx=ctx, adapters=[telegram])

    result = await tool.execute(content_type="file", filename="informe.pdf", caption="el informe")

    assert result.success is True
    assert _out(result)["channel"] == "telegram"
    telegram.send.assert_awaited_once_with(
        chat_id="-100",
        kind=OutboundKind.FILE,
        sources=[doc.resolve()],
        caption="el informe",
        record_history=True,
    )


# --- failures: nothing delivered -------------------------------------------------


async def _assert_fails(tool: SendFileTool, adapters: list[MagicMock], retryable: bool, **kw):
    result = await tool.execute(**kw)
    assert result.success is False
    assert result.retryable is retryable
    assert result.error
    assert json.loads(result.output) == {"success": False, "error": result.error}
    for adapter in adapters:
        adapter.send.assert_not_awaited()
    return result


async def test_no_conversation_context_fails_not_retryable(workspace: Path) -> None:
    gateway = _adapter("gateway")
    _file(workspace)
    tool, _ = _tool(workspace, ctx=None, adapters=[gateway])

    result = await _assert_fails(tool, [gateway], False, content_type="photo", filename="foto.jpg")

    assert "conversación" in result.error


# --- turns without a sender (scheduled agent_send, [bg-N]) ---------------------


async def test_turn_without_sender_delivers_to_the_conversation_of_its_scope(
    workspace: Path,
) -> None:
    """A scheduled ``agent_send`` runs with ctx=None but inside the conversation of its
    ``output_channel``: the file goes to that conversation (the bare gateway session)."""
    gateway = _adapter("gateway")
    report = _file(workspace, "informe.pdf", b"%PDF")
    tool, _ = _tool(workspace, ctx=None, adapters=[gateway], scope=TurnScope("gateway", "sess-1"))

    result = await tool.execute(content_type="file", filename="informe.pdf")

    assert result.success is True
    assert _out(result)["channel"] == "gateway"
    gateway.send.assert_awaited_once_with(
        chat_id="sess-1",
        kind=OutboundKind.FILE,
        sources=[report.resolve()],
        caption=None,
        record_history=True,
    )


async def test_turn_without_sender_delivers_to_a_telegram_chat(workspace: Path) -> None:
    telegram = _adapter("telegram")
    report = _file(workspace, "informe.pdf", b"%PDF")
    tool, _ = _tool(
        workspace, ctx=None, adapters=[telegram], scope=TurnScope("telegram", "987654321")
    )

    result = await tool.execute(content_type="file", filename="informe.pdf")

    assert result.success is True
    telegram.send.assert_awaited_once_with(
        chat_id="987654321",
        kind=OutboundKind.FILE,
        sources=[report.resolve()],
        caption=None,
        record_history=True,
    )


@pytest.mark.parametrize(
    "scope",
    [None, TurnScope("", ""), TurnScope("gateway", ""), TurnScope("", "sess-1")],
)
async def test_turn_without_sender_nor_conversation_keeps_failing(
    workspace: Path, scope: TurnScope | None
) -> None:
    gateway = _adapter("gateway")
    _file(workspace)
    tool, _ = _tool(workspace, ctx=None, adapters=[gateway], scope=scope)

    result = await _assert_fails(tool, [gateway], False, content_type="photo", filename="foto.jpg")

    assert "conversación" in result.error


async def test_the_channel_context_wins_over_the_turn_scope(workspace: Path) -> None:
    gateway = _adapter("gateway")
    _file(workspace)
    tool, _ = _tool(
        workspace,
        ctx=_gateway_ctx(),
        adapters=[gateway],
        scope=TurnScope("gateway", "other-session"),
    )

    result = await tool.execute(content_type="photo", filename="foto.jpg")

    assert result.success is True
    assert gateway.send.await_args.kwargs["chat_id"] == "marta/sess-1"


async def test_turn_scope_on_a_channel_without_outbound_fails(workspace: Path) -> None:
    gateway = _adapter("gateway")
    _file(workspace)
    tool, _ = _tool(workspace, ctx=None, adapters=[gateway], scope=TurnScope("rest", "c"))

    await _assert_fails(tool, [gateway], False, content_type="photo", filename="foto.jpg")


async def test_channel_without_outbound_fails_not_retryable(workspace: Path) -> None:
    gateway = _adapter("gateway")
    _file(workspace)
    ctx = ChannelContext(channel_type="rest", user_id="u", chat_id="c")
    tool, _ = _tool(workspace, ctx=ctx, adapters=[gateway])

    result = await _assert_fails(tool, [gateway], False, content_type="photo", filename="foto.jpg")

    assert "rest" in result.error


async def test_unsupported_kind_for_the_channel_names_kind_and_channel(workspace: Path) -> None:
    gateway = _adapter("gateway", {OutboundKind.TEXT, OutboundKind.PHOTO})
    _file(workspace, "v.mp4")
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    result = await _assert_fails(tool, [gateway], False, content_type="video", filename="v.mp4")

    assert "video" in result.error
    assert "gateway" in result.error


async def test_ephemeral_gateway_turn_is_rejected(workspace: Path) -> None:
    gateway = _adapter("gateway")
    _file(workspace)
    ctx = ChannelContext(channel_type="gateway", user_id="marta", chat_id="eph:abc", ephemeral=True)
    tool, _ = _tool(workspace, ctx=ctx, adapters=[gateway])

    result = await _assert_fails(tool, [gateway], False, content_type="photo", filename="foto.jpg")

    assert result.success is False
    assert result.retryable is False
    assert "efímer" in result.error


async def test_file_over_the_cap_is_rejected_naming_the_limit(workspace: Path) -> None:
    gateway = _adapter("gateway")
    _file(workspace, "big.bin", b"x" * (MB + 1))
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway], max_bytes={"gateway": MB})

    result = await _assert_fails(tool, [gateway], False, content_type="file", filename="big.bin")

    assert "1 MB" in result.error
    assert "big.bin" in result.error


async def test_file_exactly_at_the_cap_is_delivered(workspace: Path) -> None:
    gateway = _adapter("gateway")
    _file(workspace, "ok.bin", b"x" * MB)
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway], max_bytes={"gateway": MB})

    result = await tool.execute(content_type="file", filename="ok.bin")

    assert result.success is True
    gateway.send.assert_awaited_once()


async def test_one_oversized_file_in_an_album_blocks_the_whole_album(workspace: Path) -> None:
    gateway = _adapter("gateway")
    _file(workspace, "a.jpg")
    _file(workspace, "b.jpg", b"x" * (MB + 1))
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway], max_bytes={"gateway": MB})

    result = await _assert_fails(
        tool, [gateway], False, content_type="album", filename=["a.jpg", "b.jpg"]
    )

    assert "b.jpg" in result.error


async def test_cap_of_another_channel_does_not_apply(workspace: Path) -> None:
    telegram = _adapter("telegram")
    _file(workspace, "big.bin", b"x" * (MB + 1))
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool, _ = _tool(workspace, ctx=ctx, adapters=[telegram], max_bytes={"gateway": MB})

    result = await tool.execute(content_type="file", filename="big.bin")

    assert result.success is True
    telegram.send.assert_awaited_once()


async def test_path_escaping_the_workspace_is_rejected(workspace: Path, tmp_path: Path) -> None:
    gateway = _adapter("gateway")
    outside = tmp_path / "secreto.txt"
    outside.write_text("x")
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    result = await _assert_fails(tool, [gateway], False, content_type="file", filename=str(outside))

    assert "escapa" in result.error


async def test_missing_file_is_rejected(workspace: Path) -> None:
    gateway = _adapter("gateway")
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    result = await _assert_fails(tool, [gateway], False, content_type="file", filename="nada.bin")

    assert "no encontrado" in result.error


async def test_invalid_content_type_is_rejected(workspace: Path) -> None:
    gateway = _adapter("gateway")
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    await _assert_fails(tool, [gateway], False, content_type="gif", filename="x")


async def test_album_requires_a_list_and_single_rejects_a_list(workspace: Path) -> None:
    gateway = _adapter("gateway")
    _file(workspace)
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    await _assert_fails(tool, [gateway], False, content_type="album", filename="foto.jpg")
    await _assert_fails(tool, [gateway], False, content_type="photo", filename=["foto.jpg"])


async def test_transport_error_is_retryable(workspace: Path) -> None:
    gateway = _adapter("gateway")
    gateway.send.side_effect = RuntimeError("el canal no está disponible")
    _file(workspace)
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    result = await tool.execute(content_type="photo", filename="foto.jpg")

    assert result.success is False
    assert result.retryable is True
    assert "el canal no está disponible" in (result.error or "")


async def test_adapter_value_error_is_not_retryable(workspace: Path) -> None:
    gateway = _adapter("gateway")
    gateway.send.side_effect = ValueError("destino inválido")
    _file(workspace)
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    result = await tool.execute(content_type="photo", filename="foto.jpg")

    assert result.success is False
    assert result.retryable is False
    assert result.error == "destino inválido"


# --- send_to_telegram: unchanged ---------------------------------------------------


async def test_send_to_telegram_is_unchanged(workspace: Path) -> None:
    telegram = _adapter("telegram")
    photo = _file(workspace)
    registry = ChannelOutboundRegistry()
    registry.register(telegram)
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = SendToTelegramTool(
        registry=registry,
        workspace=workspace,
        containment="strict",
        get_channel_context=lambda: ctx,
    )

    result = await tool.execute(content_type="photo", filename="foto.jpg", caption="hola")

    assert result.success is True
    assert _out(result) == {
        "sent": True,
        "content_type": "photo",
        "count": 1,
        "chat_id": "-100",
    }
    telegram.send.assert_awaited_once_with(
        chat_id="-100",
        kind=OutboundKind.PHOTO,
        sources=[photo.resolve()],
        caption="hola",
        record_history=True,
    )

    gateway_tool = SendToTelegramTool(
        registry=registry,
        workspace=workspace,
        containment="strict",
        get_channel_context=lambda: _gateway_ctx(),
    )
    rejected = await gateway_tool.execute(content_type="photo", filename="foto.jpg")
    assert rejected.success is False
    assert rejected.retryable is False
    assert rejected.error == "send_to_telegram no soporta el canal 'gateway' (solo telegram)."
    telegram.send.assert_awaited_once()


async def test_directory_is_rejected_as_not_a_file_not_as_over_the_cap(workspace: Path) -> None:
    gateway = _adapter("gateway")
    (workspace / "carpeta").mkdir()
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway], max_bytes={"gateway": 1})

    result = await _assert_fails(tool, [gateway], False, content_type="file", filename="carpeta")

    assert "no es un fichero" in (result.error or "")
    assert "límite" not in (result.error or "")


async def test_directory_inside_an_album_is_rejected(workspace: Path) -> None:
    gateway = _adapter("gateway")
    _file(workspace, "a.jpg")
    (workspace / "carpeta").mkdir()
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway])

    result = await _assert_fails(
        tool, [gateway], False, content_type="album", filename=["a.jpg", "carpeta"]
    )

    assert "no es un fichero" in (result.error or "")


async def test_file_removed_after_the_existence_check_gives_the_not_found_error(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _adapter("gateway")
    vanished = workspace / "efimero.bin"  # never created: gone by the time it is stat'ed
    monkeypatch.setattr(
        "inaki.tools.builtin.send_file.resolve_attachment_paths",
        lambda *args, **kwargs: [vanished],
    )
    tool, _ = _tool(workspace, ctx=_gateway_ctx(), adapters=[gateway], max_bytes={"gateway": MB})

    result = await _assert_fails(
        tool, [gateway], False, content_type="file", filename="efimero.bin"
    )

    assert "archivo no encontrado" in (result.error or "")
    assert str(vanished) in (result.error or "")
