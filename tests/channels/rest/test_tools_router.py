"""Tests para el router de tools admin.

Cubre los tres endpoints:
  GET  /admin/tool/list    — lista tools del agente
  POST /admin/tool/invoke  — invoca tool del agente
  POST /admin/send         — envía mensaje via ChannelOutboundRegistry

Escenarios cubiertos:
  GET /admin/tool/list:
    - Happy path — lista tools del agente
    - agent_id desconocido → 404 con error_code agent_not_found
    - Sin X-Admin-Key → 401

  POST /admin/tool/invoke:
    - Happy path — tool ejecutada con éxito
    - Tool no registrada → 200 con success=False (el registry maneja esto)
    - Agente desconocido → 404
    - Exception inesperada en execute() → 500
    - Sin auth → 401

  POST /admin/send:
    - TEXT happy path
    - PHOTO happy path
    - ALBUM happy path
    - kind no soportado por el adapter → 422 unsupported_kind
    - Canal no registrado → 404 channel_not_registered
    - FileNotFoundError en adapter.send() → 404 source_not_found
    - RuntimeError (canal no disponible) → 503 channel_unavailable
    - Validaciones pydantic: kind=text sin text → 422
    - Validaciones pydantic: kind=photo con 2 sources → 422
    - Sin auth → 401
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.channels.rest.app import create_admin_app
from inaki.channels.telegram.config import (
    BroadcastConfig,
    BroadcastEmitConfig,
    BroadcastServerConfig,
    TelegramChannelConfig,
)

VALID_KEY = {"X-Admin-Key": "clave-test"}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_tool_schema(name: str, description: str) -> dict:
    """Helper para construir un schema OpenAI de tool fake."""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": {}},
        },
    }


@pytest.fixture
def mock_tools_registry() -> MagicMock:
    """Mock del ToolRegistry con get_schemas y execute."""
    registry = MagicMock()
    registry.spends_user_message.return_value = False
    registry.get_schemas.return_value = [
        _make_tool_schema("web_search", "Busca en la web"),
        _make_tool_schema("shell_exec", "Ejecuta un comando"),
    ]
    # execute devuelve un objeto ToolResult-like por defecto
    ok_result = MagicMock()
    ok_result.tool_name = "web_search"
    ok_result.output = '{"results": []}'
    ok_result.success = True
    ok_result.error = None
    registry.execute = AsyncMock(return_value=ok_result)
    return registry


@pytest.fixture
def mock_channel_adapter() -> MagicMock:
    """Mock de IChannelOutbound que soporta TEXT, PHOTO y ALBUM."""
    adapter = MagicMock()
    adapter.channel_name = "telegram"
    adapter.capabilities.return_value = {OutboundKind.TEXT, OutboundKind.PHOTO, OutboundKind.ALBUM}
    adapter.send = AsyncMock(return_value=None)
    return adapter


@pytest.fixture
def mock_outbound_registry(mock_channel_adapter: MagicMock) -> MagicMock:
    """Mock del ChannelOutboundRegistry con canal telegram registrado."""
    registry = MagicMock()
    registry.get.return_value = mock_channel_adapter
    registry.list_channels.return_value = ["telegram"]
    return registry


@pytest.fixture
def mock_agent_container(
    mock_tools_registry: MagicMock, mock_outbound_registry: MagicMock
) -> MagicMock:
    """Mock de AgentContainer con _tools y channel_outbound_registry.

    El agente no declara ``channels.telegram`` (``agent_config.telegram`` es
    ``None``) para que el path de broadcast no explote en los tests existentes:
    sin bloque rige el default del schema (emit_assistant=True), pero
    emitter=None → broadcasted=False sin error.
    """
    container = MagicMock()
    container.tools = mock_tools_registry
    container.channel_outbound_registry = mock_outbound_registry
    # Evitar que MagicMock devuelva MagicMock en las navegaciones de config
    container.agent_config.channels = {}
    container.agent_config.telegram = None
    return container


@pytest.fixture
def mock_app_container(mock_agent_container: MagicMock) -> MagicMock:
    """Mock de AppContainer con agente 'foo' registrado."""
    app_container = MagicMock()
    app_container.agents = {"foo": mock_agent_container}
    return app_container


@pytest.fixture
def app(mock_app_container: MagicMock):
    """FastAPI app del admin server para los tests."""
    return create_admin_app(mock_app_container, admin_auth_key="clave-test")


# ---------------------------------------------------------------------------
# GET /admin/tool/list — happy path
# ---------------------------------------------------------------------------


async def test_list_tools_happy_path(app, mock_tools_registry: MagicMock) -> None:
    """GET /admin/tool/list con agente válido → 200 con lista de tools."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get("/admin/tool/list", params={"agent_id": "foo"}, headers=VALID_KEY)
    assert resp.status_code == 200
    data = resp.json()
    assert "tools" in data
    assert len(data["tools"]) == 2
    names = [t["name"] for t in data["tools"]]
    assert "web_search" in names
    assert "shell_exec" in names
    assert data["tools"][0]["description"] == "Busca en la web"
    assert "parameters_schema" in data["tools"][0]


# ---------------------------------------------------------------------------
# GET /admin/tool/list — errores
# ---------------------------------------------------------------------------


async def test_list_tools_unknown_agent_404(app) -> None:
    """GET /admin/tool/list con agent_id inexistente → 404 agent_not_found."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get("/admin/tool/list", params={"agent_id": "ghost"}, headers=VALID_KEY)
    assert resp.status_code == 404
    assert resp.json()["detail"]["error_code"] == "agent_not_found"


async def test_list_tools_without_auth_401(app) -> None:
    """GET /admin/tool/list sin X-Admin-Key → 401."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get("/admin/tool/list", params={"agent_id": "foo"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# POST /admin/tool/invoke — happy path
# ---------------------------------------------------------------------------


async def test_invoke_tool_happy_path(app, mock_tools_registry: MagicMock) -> None:
    """POST /admin/tool/invoke → 200 con output de la tool."""
    body = {"agent_id": "foo", "tool_name": "web_search", "args": {"query": "Python"}}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/tool/invoke", json=body, headers=VALID_KEY)
    assert resp.status_code == 200
    data = resp.json()
    assert data["tool_name"] == "web_search"
    assert data["success"] is True
    assert data["error"] is None
    mock_tools_registry.execute.assert_awaited_once_with(
        "web_search", {"query": "Python"}, operator=True
    )


async def test_invoke_rejects_what_only_a_user_message_allows(
    app, mock_tools_registry: MagicMock
) -> None:
    """La admin key no prueba que lo pidió la persona: un agente con shell también la alcanza."""
    mock_tools_registry.spends_user_message.return_value = True
    args = {"resume": "bg-1000", "task": "x", "force_resume": True}
    body = {"agent_id": "foo", "tool_name": "delegate", "args": args}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/tool/invoke", json=body, headers=VALID_KEY)

    assert resp.status_code == 200 and resp.json()["success"] is False
    mock_tools_registry.spends_user_message.assert_called_once_with("delegate", args)
    mock_tools_registry.execute.assert_not_awaited()


# ---------------------------------------------------------------------------
# POST /admin/tool/invoke — tool no registrada → 200 success=False
# ---------------------------------------------------------------------------


async def test_invoke_tool_unregistered_200_success_false(
    app, mock_tools_registry: MagicMock
) -> None:
    """Tool no registrada → el registry devuelve ToolResult(success=False), el endpoint 200."""
    failure_result = MagicMock()
    failure_result.tool_name = "no_existe"
    failure_result.output = "Tool 'no_existe' no encontrada."
    failure_result.success = False
    failure_result.error = "Tool no registrada: no_existe"
    mock_tools_registry.execute.return_value = failure_result

    body = {"agent_id": "foo", "tool_name": "no_existe", "args": {}}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/tool/invoke", json=body, headers=VALID_KEY)
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is False
    assert "no registrada" in data["error"]


# ---------------------------------------------------------------------------
# POST /admin/tool/invoke — errores
# ---------------------------------------------------------------------------


async def test_invoke_tool_unknown_agent_404(app) -> None:
    """POST /admin/tool/invoke con agent_id inexistente → 404."""
    body = {"agent_id": "ghost", "tool_name": "web_search", "args": {}}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/tool/invoke", json=body, headers=VALID_KEY)
    assert resp.status_code == 404
    assert resp.json()["detail"]["error_code"] == "agent_not_found"


async def test_invoke_tool_unexpected_exception_500(app, mock_tools_registry: MagicMock) -> None:
    """Si execute() levanta una excepción inesperada → 500 internal_error."""
    mock_tools_registry.execute.side_effect = RuntimeError("error interno inesperado")
    body = {"agent_id": "foo", "tool_name": "web_search", "args": {}}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/tool/invoke", json=body, headers=VALID_KEY)
    assert resp.status_code == 500
    assert resp.json()["detail"]["error_code"] == "internal_error"


async def test_invoke_tool_without_auth_401(app) -> None:
    """POST /admin/tool/invoke sin X-Admin-Key → 401."""
    body = {"agent_id": "foo", "tool_name": "web_search", "args": {}}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/tool/invoke", json=body)
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# POST /admin/send — happy paths
# ---------------------------------------------------------------------------


async def test_send_text_happy(app, mock_channel_adapter: MagicMock) -> None:
    """POST /admin/send kind=text → 200 y adapter.send() llamado con text."""
    body = {
        "agent_id": "foo",
        "channel": "telegram",
        "chat_id": "123456",
        "kind": "text",
        "text": "Hola mundo",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body, headers=VALID_KEY)
    assert resp.status_code == 200
    data = resp.json()
    assert data["sent"] is True
    assert data["channel"] == "telegram"
    assert data["kind"] == "text"
    mock_channel_adapter.send.assert_awaited_once()
    call_kwargs = mock_channel_adapter.send.call_args.kwargs
    assert call_kwargs["text"] == "Hola mundo"
    assert call_kwargs["kind"] == OutboundKind.TEXT


async def test_send_photo_happy(app, mock_channel_adapter: MagicMock) -> None:
    """POST /admin/send kind=photo → 200 y adapter.send() con sources como Path."""
    from pathlib import Path

    body = {
        "agent_id": "foo",
        "channel": "telegram",
        "chat_id": "123456",
        "kind": "photo",
        "sources": ["/tmp/foto.jpg"],
        "caption": "Mi foto",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body, headers=VALID_KEY)
    assert resp.status_code == 200
    call_kwargs = mock_channel_adapter.send.call_args.kwargs
    assert call_kwargs["sources"] == [Path("/tmp/foto.jpg")]
    assert call_kwargs["caption"] == "Mi foto"
    assert call_kwargs["kind"] == OutboundKind.PHOTO


async def test_send_album_happy(app, mock_channel_adapter: MagicMock) -> None:
    """POST /admin/send kind=album con múltiples sources → 200."""
    body = {
        "agent_id": "foo",
        "channel": "telegram",
        "chat_id": "123456",
        "kind": "album",
        "sources": ["/tmp/a.jpg", "/tmp/b.jpg"],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body, headers=VALID_KEY)
    assert resp.status_code == 200
    assert resp.json()["kind"] == "album"


# ---------------------------------------------------------------------------
# POST /admin/send — errores del adapter
# ---------------------------------------------------------------------------


async def test_send_unregistered_channel_404(app, mock_outbound_registry: MagicMock) -> None:
    """Canal no registrado en el registry → 404 channel_not_registered."""
    mock_outbound_registry.get.side_effect = KeyError("no hay adapter para 'slack'")
    mock_outbound_registry.list_channels.return_value = ["telegram"]
    body = {
        "agent_id": "foo",
        "channel": "slack",
        "chat_id": "C123",
        "kind": "text",
        "text": "hola",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body, headers=VALID_KEY)
    assert resp.status_code == 404
    assert resp.json()["detail"]["error_code"] == "channel_not_registered"


async def test_send_unsupported_kind_422(app, mock_channel_adapter: MagicMock) -> None:
    """Kind válido pero no soportado por el adapter → 422 unsupported_kind."""
    # El adapter solo soporta TEXT, PHOTO, ALBUM — VIDEO no está
    mock_channel_adapter.capabilities.return_value = {OutboundKind.TEXT}
    body = {
        "agent_id": "foo",
        "channel": "telegram",
        "chat_id": "123456",
        "kind": "video",
        "sources": ["/tmp/video.mp4"],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body, headers=VALID_KEY)
    assert resp.status_code == 422
    assert resp.json()["detail"]["error_code"] == "unsupported_kind"


async def test_send_file_not_found_404(app, mock_channel_adapter: MagicMock) -> None:
    """FileNotFoundError en adapter.send() → 404 source_not_found."""
    mock_channel_adapter.send.side_effect = FileNotFoundError("archivo no existe")
    body = {
        "agent_id": "foo",
        "channel": "telegram",
        "chat_id": "123456",
        "kind": "photo",
        "sources": ["/tmp/no_existe.jpg"],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body, headers=VALID_KEY)
    assert resp.status_code == 404
    assert resp.json()["detail"]["error_code"] == "source_not_found"


async def test_send_channel_unavailable_503(app, mock_channel_adapter: MagicMock) -> None:
    """RuntimeError en adapter.send() → 503 channel_unavailable."""
    mock_channel_adapter.send.side_effect = RuntimeError("Telegram no está disponible")
    body = {
        "agent_id": "foo",
        "channel": "telegram",
        "chat_id": "123456",
        "kind": "text",
        "text": "hola",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body, headers=VALID_KEY)
    assert resp.status_code == 503
    assert resp.json()["detail"]["error_code"] == "channel_unavailable"


# ---------------------------------------------------------------------------
# POST /admin/send — validaciones pydantic
# ---------------------------------------------------------------------------


async def test_send_text_without_text_422(app) -> None:
    """kind=text sin campo 'text' → 422 (validación pydantic)."""
    body = {
        "agent_id": "foo",
        "channel": "telegram",
        "chat_id": "123456",
        "kind": "text",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body, headers=VALID_KEY)
    assert resp.status_code == 422


async def test_send_photo_with_two_sources_422(app) -> None:
    """kind=photo con 2 sources → 422 (requiere exactamente 1)."""
    body = {
        "agent_id": "foo",
        "channel": "telegram",
        "chat_id": "123456",
        "kind": "photo",
        "sources": ["/tmp/a.jpg", "/tmp/b.jpg"],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body, headers=VALID_KEY)
    assert resp.status_code == 422


async def test_send_invalid_kind_422(app) -> None:
    """kind desconocido (ej. 'gif') → 422 (validación pydantic)."""
    body = {
        "agent_id": "foo",
        "channel": "telegram",
        "chat_id": "123456",
        "kind": "gif",
        "sources": ["/tmp/a.gif"],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body, headers=VALID_KEY)
    assert resp.status_code == 422


async def test_send_without_auth_401(app) -> None:
    """POST /admin/send sin X-Admin-Key → 401."""
    body = {
        "agent_id": "foo",
        "channel": "telegram",
        "chat_id": "123456",
        "kind": "text",
        "text": "hola",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post("/admin/send", json=body)
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# POST /admin/send — broadcast
# ---------------------------------------------------------------------------


def _telegram_cfg_with_emit(emit_flag: bool) -> TelegramChannelConfig:
    """``channels.telegram`` validado con ``broadcast.emit.assistant_response``.

    El bloque llega al router como el modelo ya validado por ``AgentConfig``,
    no como dict crudo: por eso se construye el schema real y no un literal.
    """
    return TelegramChannelConfig(
        token="dummy-token",
        broadcast=BroadcastConfig(
            auth="secreto-compartido",
            server=BroadcastServerConfig(port=9099),
            emit=BroadcastEmitConfig(assistant_response=emit_flag),
        ),
    )
