"""Tests para DownloadFromTelegramTool."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from inaki.channels.telegram.files.model import TelegramFileRecord
from inaki.channels.telegram.tools.download_from_telegram_tool import (
    DownloadFromTelegramTool,
)
from inaki.shared.channel_context import ChannelContext


def _record(**kwargs) -> TelegramFileRecord:
    base = dict(
        agent_id="test",
        channel="telegram",
        chat_id="-100",
        content_type="photo",
        file_id="F-1",
        file_unique_id="U-1",
        media_group_id=None,
        caption=None,
        history_id=None,
        mime_type="image/jpeg",
        received_at=datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc),
    )
    base.update(kwargs)
    return TelegramFileRecord(**base)  # type: ignore[arg-type]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


@pytest.fixture
def repo() -> AsyncMock:
    return AsyncMock()


class _FakeDownloader:
    """Implementación concreta — más predecible que AsyncMock con async side_effect."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Path]] = []
        self.side_effect: Exception | None = None

    async def download(self, *, file_id: str, dest: Path) -> None:
        self.calls.append((file_id, dest))
        if self.side_effect is not None:
            raise self.side_effect
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"binary")

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def assert_not_awaited(self) -> None:
        assert not self.calls, f"esperaba 0 calls, hubo {len(self.calls)}"


@pytest.fixture
def downloader() -> _FakeDownloader:
    return _FakeDownloader()


def _make_tool(
    *, repo, downloader, workspace, ctx: ChannelContext | None
) -> DownloadFromTelegramTool:
    return DownloadFromTelegramTool(
        repo=repo,
        downloader=downloader,
        workspace=workspace,
        agent_id="test",
        get_channel_context=lambda: ctx,
    )


# ---------------------------------------------------------------------------
# Camino feliz
# ---------------------------------------------------------------------------


async def test_downloads_and_returns_paths(repo, downloader, workspace):
    repo.query_recent.return_value = [_record(file_unique_id="U1"), _record(file_unique_id="U2")]
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    result = await tool.execute(content_type="photo", count=2)

    assert result.success is True
    payload = json.loads(result.output)
    assert payload["count"] == 2
    paths = [Path(f["path"]) for f in payload["files"]]
    assert all(p.exists() for p in paths)
    assert all(p.parent == workspace / "telegram" for p in paths)
    assert downloader.call_count == 2


async def test_cache_hit_does_not_redownload(repo, downloader, workspace):
    repo.query_recent.return_value = [_record(file_unique_id="U1")]
    # Pre-creo el archivo destino
    (workspace / "telegram").mkdir()
    (workspace / "telegram" / "U1.jpg").write_bytes(b"viejo")

    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    result = await tool.execute(content_type="photo")
    assert result.success is True
    # No descargó
    downloader.assert_not_awaited()
    # Y mantuvo los bytes viejos
    assert (workspace / "telegram" / "U1.jpg").read_bytes() == b"viejo"


async def test_extension_inferred_from_mime(repo, downloader, workspace):
    repo.query_recent.return_value = [
        _record(file_unique_id="U-png", mime_type="image/png"),
        _record(file_unique_id="U-pdf", content_type="file", mime_type="application/pdf"),
    ]
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    result = await tool.execute(content_type="photo")
    assert result.success is True
    payload = json.loads(result.output)
    names = sorted(Path(f["path"]).name for f in payload["files"])
    assert names == ["U-pdf.pdf", "U-png.png"]


async def test_default_extension_if_unknown_mime(repo, downloader, workspace):
    repo.query_recent.return_value = [_record(file_unique_id="U", mime_type=None)]
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    result = await tool.execute(content_type="photo")
    assert result.success is True
    payload = json.loads(result.output)
    assert Path(payload["files"][0]["path"]).suffix == ".jpg"


async def test_returns_received_at_with_z(repo, downloader, workspace):
    repo.query_recent.return_value = [
        _record(
            received_at=datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
        )
    ]
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    result = await tool.execute(content_type="photo")
    payload = json.loads(result.output)
    assert payload["files"][0]["received_at"].endswith("Z")


# ---------------------------------------------------------------------------
# Filtros temporales
# ---------------------------------------------------------------------------


async def test_without_since_passes_no_filters_to_repo(repo, downloader, workspace):
    repo.query_recent.return_value = []
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    await tool.execute(content_type="photo")

    kwargs = repo.query_recent.call_args.kwargs
    assert kwargs["since"] is None
    assert kwargs["until"] is None


async def test_until_only_is_ignored(repo, downloader, workspace):
    repo.query_recent.return_value = []
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    await tool.execute(content_type="photo", until="2026-05-01T12:00:00")

    kwargs = repo.query_recent.call_args.kwargs
    assert kwargs["since"] is None
    assert kwargs["until"] is None


async def test_since_only_applies_until_default_now(repo, downloader, workspace):
    repo.query_recent.return_value = []
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    await tool.execute(content_type="photo", since="2026-05-01T10:00:00")

    kwargs = repo.query_recent.call_args.kwargs
    assert kwargs["since"] == datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
    assert kwargs["until"] is not None
    assert kwargs["until"].tzinfo == timezone.utc


async def test_naive_since_is_interpreted_as_utc(repo, downloader, workspace):
    repo.query_recent.return_value = []
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    await tool.execute(content_type="photo", since="2026-05-01T08:00:00")

    kwargs = repo.query_recent.call_args.kwargs
    assert kwargs["since"] == datetime(2026, 5, 1, 8, 0, tzinfo=timezone.utc)


async def test_since_with_offset_is_normalized_to_utc(repo, downloader, workspace):
    repo.query_recent.return_value = []
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    await tool.execute(content_type="photo", since="2026-05-01T10:00:00+02:00")

    kwargs = repo.query_recent.call_args.kwargs
    # +02:00 → 08:00 UTC
    assert kwargs["since"] == datetime(2026, 5, 1, 8, 0, tzinfo=timezone.utc)


async def test_until_before_since_fails(repo, downloader, workspace):
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    result = await tool.execute(
        content_type="photo",
        since="2026-05-02T10:00:00",
        until="2026-05-01T10:00:00",
    )
    assert result.success is False
    assert ">=" in result.error or "since" in result.error.lower()


async def test_invalid_iso_fails(repo, downloader, workspace):
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    result = await tool.execute(content_type="photo", since="ayer")
    assert result.success is False
    assert "iso" in result.error.lower()


# ---------------------------------------------------------------------------
# Validación
# ---------------------------------------------------------------------------


async def test_fails_invalid_content_type(repo, downloader, workspace):
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)
    result = await tool.execute(content_type="raro")
    assert result.success is False


async def test_invalid_count(repo, downloader, workspace):
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)
    result = await tool.execute(content_type="photo", count=0)
    assert result.success is False


async def test_fails_without_channel_context(repo, downloader, workspace):
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=None)
    result = await tool.execute(content_type="photo")
    assert result.success is False


async def test_fails_non_telegram_channel(repo, downloader, workspace):
    ctx = ChannelContext(channel_type="cli", user_id="local")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)
    result = await tool.execute(content_type="photo")
    assert result.success is False


async def test_passes_chat_id_and_agent_id_to_repo(repo, downloader, workspace):
    repo.query_recent.return_value = []
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-555")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    await tool.execute(content_type="audio", count=3)

    kwargs = repo.query_recent.call_args.kwargs
    assert kwargs["agent_id"] == "test"
    assert kwargs["chat_id"] == "-555"
    assert kwargs["channel"] == "telegram"
    assert kwargs["content_type"] == "audio"
    assert kwargs["count"] == 3


async def test_explicit_chat_id_takes_priority_over_context(repo, downloader, workspace):
    repo.query_recent.return_value = []
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    await tool.execute(content_type="photo", chat_id="-999")

    kwargs = repo.query_recent.call_args.kwargs
    assert kwargs["chat_id"] == "-999"


async def test_explicit_chat_id_works_without_context(repo, downloader, workspace):
    repo.query_recent.return_value = []
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=None)

    result = await tool.execute(content_type="photo", chat_id="-777")

    assert result.success is True
    kwargs = repo.query_recent.call_args.kwargs
    assert kwargs["chat_id"] == "-777"
    assert kwargs["channel"] == "telegram"


async def test_explicit_chat_id_works_in_non_telegram_channel(repo, downloader, workspace):
    repo.query_recent.return_value = []
    ctx = ChannelContext(channel_type="cli", user_id="local")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    result = await tool.execute(content_type="photo", chat_id="-555")

    assert result.success is True
    kwargs = repo.query_recent.call_args.kwargs
    assert kwargs["chat_id"] == "-555"


async def test_empty_chat_id_falls_back_to_context(repo, downloader, workspace):
    repo.query_recent.return_value = []
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    await tool.execute(content_type="photo", chat_id="   ")

    kwargs = repo.query_recent.call_args.kwargs
    assert kwargs["chat_id"] == "-100"


async def test_download_error_is_retryable(repo, workspace):
    repo.query_recent.return_value = [_record()]
    downloader = _FakeDownloader()
    downloader.side_effect = TimeoutError("net down")
    ctx = ChannelContext(channel_type="telegram", user_id="42", chat_id="-100")
    tool = _make_tool(repo=repo, downloader=downloader, workspace=workspace, ctx=ctx)

    result = await tool.execute(content_type="photo")
    assert result.success is False
    assert result.retryable is True
