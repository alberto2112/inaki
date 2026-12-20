"""SendArtifactTool: pack a workspace folder into a .iart and deliver it as a FILE."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.shared.channel_context import ChannelContext, TurnScope
from inaki.tools.builtin.send_artifact import SendArtifactTool


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "artifacts" / "grafico").mkdir(parents=True)
    (ws / "artifacts" / "grafico" / "index.html").write_text("<h1>hola</h1>")
    return ws


def _adapter(name: str = "gateway", kinds: set[OutboundKind] | None = None) -> MagicMock:
    adapter = MagicMock()
    adapter.channel_name = name
    adapter.capabilities.return_value = set(OutboundKind) if kinds is None else kinds
    adapter.send = AsyncMock()
    return adapter


def _ctx(**overrides: object) -> ChannelContext:
    base: dict[str, object] = {
        "channel_type": "gateway",
        "user_id": "marta",
        "chat_id": "sess-1",
        "reply_to": "marta/sess-1",
    }
    base.update(overrides)
    return ChannelContext(**base)  # type: ignore[arg-type]


def _tool(
    workspace: Path,
    *,
    ctx: ChannelContext | None,
    adapter: MagicMock | None = None,
    tool_calls_persisted: bool = False,
    max_bytes: dict[str, int] | None = None,
    scope: TurnScope | None = None,
) -> SendArtifactTool:
    registry = ChannelOutboundRegistry()
    registry.register(adapter if adapter is not None else _adapter())
    return SendArtifactTool(
        registry=registry,
        workspace=workspace,
        get_channel_context=lambda: ctx,
        get_turn_scope=lambda: scope,
        tool_calls_persisted=tool_calls_persisted,
        max_bytes_by_channel=max_bytes or {},
    )


def test_identity_of_the_tool() -> None:
    assert SendArtifactTool.name == "send_artifact"
    assert "index.html" in SendArtifactTool.description
    assert SendArtifactTool.parameters_schema["required"] == ["path"]
    for keyword in ("artifact", "lienzo", "canvas", "page interactive"):
        assert keyword in SendArtifactTool.routing_keywords


async def test_happy_path_delivers_the_iart_as_a_file(workspace: Path) -> None:
    adapter = _adapter()
    tool = _tool(workspace, ctx=_ctx(), adapter=adapter)

    result = await tool.execute(path="artifacts/grafico", caption=" el gráfico ")

    assert result.success is True
    iart = workspace / "artifacts" / "grafico.iart"
    assert iart.is_file()
    adapter.send.assert_awaited_once_with(
        chat_id="marta/sess-1",
        kind=OutboundKind.FILE,
        sources=[iart],
        caption="el gráfico",
        record_history=True,
    )
    assert json.loads(result.output) == {
        "sent": True,
        "path": str(iart),
        "files": 1,
        "channel": "gateway",
    }


async def test_record_history_is_off_when_the_tool_loop_persists(workspace: Path) -> None:
    adapter = _adapter()
    tool = _tool(workspace, ctx=_ctx(), adapter=adapter, tool_calls_persisted=True)

    await tool.execute(path="artifacts/grafico")

    assert adapter.send.await_args.kwargs["record_history"] is False


async def test_ephemeral_turn_is_rejected_without_packing(workspace: Path) -> None:
    adapter = _adapter()
    tool = _tool(workspace, ctx=_ctx(ephemeral=True), adapter=adapter)

    result = await tool.execute(path="artifacts/grafico")

    assert result.success is False
    assert result.retryable is False
    assert "efímer" in (result.error or "")
    assert "send_artifact" in (result.error or "")
    assert not (workspace / "artifacts" / "grafico.iart").exists()
    adapter.send.assert_not_awaited()


async def test_no_conversation_is_rejected(workspace: Path) -> None:
    result = await _tool(workspace, ctx=None).execute(path="artifacts/grafico")

    assert result.success is False
    assert "conversación" in (result.error or "")


async def test_turn_without_sender_delivers_to_the_conversation_of_its_scope(
    workspace: Path,
) -> None:
    """A scheduled ``agent_send`` (ctx=None) delivers to the conversation it runs in."""
    adapter = _adapter()
    tool = _tool(workspace, ctx=None, adapter=adapter, scope=TurnScope("gateway", "sess-1"))

    result = await tool.execute(path="artifacts/grafico")

    assert result.success is True
    assert adapter.send.await_args.kwargs["chat_id"] == "sess-1"


async def test_channel_without_files_is_rejected(workspace: Path) -> None:
    adapter = _adapter(kinds={OutboundKind.TEXT, OutboundKind.PHOTO})
    tool = _tool(workspace, ctx=_ctx(), adapter=adapter)

    result = await tool.execute(path="artifacts/grafico")

    assert result.success is False
    assert "gateway" in (result.error or "")
    adapter.send.assert_not_awaited()


async def test_packing_error_reaches_the_model(workspace: Path) -> None:
    (workspace / "artifacts" / "grafico" / "index.html").unlink()
    adapter = _adapter()
    tool = _tool(workspace, ctx=_ctx(), adapter=adapter)

    result = await tool.execute(path="artifacts/grafico")

    assert result.success is False
    assert result.retryable is False
    assert "index.html" in (result.error or "")
    assert json.loads(result.output) == {"success": False, "error": result.error}
    adapter.send.assert_not_awaited()


async def test_iart_over_the_channel_cap_is_not_sent(workspace: Path) -> None:
    (workspace / "artifacts" / "grafico" / "data.bin").write_bytes(os.urandom(4096))
    adapter = _adapter()
    tool = _tool(workspace, ctx=_ctx(), adapter=adapter, max_bytes={"gateway": 1024})

    result = await tool.execute(path="artifacts/grafico")

    assert result.success is False
    assert result.retryable is False
    assert "grafico.iart" in (result.error or "")
    adapter.send.assert_not_awaited()


async def test_transport_error_is_retryable(workspace: Path) -> None:
    adapter = _adapter()
    adapter.send.side_effect = RuntimeError("se cayó")
    tool = _tool(workspace, ctx=_ctx(), adapter=adapter)

    result = await tool.execute(path="artifacts/grafico")

    assert result.success is False
    assert result.retryable is True
