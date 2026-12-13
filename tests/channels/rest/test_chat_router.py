"""Tests para el router de chat admin — endpoints POST /turn, GET /history, DELETE /history.

Cubre tareas 5.1, 5.2, 5.3, 5.4 (TEST).

Escenarios cubiertos (spec admin-chat/spec.md):
  POST /admin/chat/turn:
    - Happy path → 200 con reply
    - Sin X-Admin-Key → 401
    - agent_id inválido → 404 con error_code agent_not_found
    - session_id ausente → 422
    - message vacío → 422
    - run_agent.execute() lanza excepción → 500

  POST /admin/chat/task (oneshot ephemeral):
    - Happy path sin scope → execute(ephemeral=True), sin channel/chat_id
    - Con channel + chat_id → execute recibe scope propagado
    - chat_id sin channel → 422 (Pydantic validator both-or-none)
    - channel sin chat_id → 422 (PR1: both-or-none)
    - Sin auth → 401
    - agent_id inválido → 404
    - message vacío → 422

  Diseño §A3 — ChannelContext:
    - execute() recibe ctx=ChannelContext("cli", session_id) — el contexto viaja
      con la llamada (la publicación/limpieza per-turno es interna a execute)
    - execute() recibe channel=""/chat_id="" explícitos (scope legacy del admin)

  GET /admin/chat/history:
    - Happy path → 200 con lista de mensajes
    - Historia vacía → 200 con lista vacía
    - agent_id inválido → 404
    - Sin auth → 401

  DELETE /admin/chat/history:
    - Happy path → 204
    - agent_id inválido → 404
    - Sin auth → 401
    - GET posterior a DELETE → lista vacía (fresh state)
"""

from __future__ import annotations

from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from inaki.channels.rest.app import create_admin_app
from inaki.shared.message import Message, Role

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_run_agent() -> MagicMock:
    """Mock de RunAgentUseCase con execute/get_history/clear_history."""
    agent = MagicMock()
    agent.execute = AsyncMock(return_value="Hola, ¿en qué te ayudo?")
    return agent


@pytest.fixture
def mock_history() -> MagicMock:
    """``ConversationHistory`` del agente: la vista humana del historial y el registro in-flight."""
    history = MagicMock()
    history.get_history = AsyncMock(return_value=[])
    history.clear_history = AsyncMock(return_value=None)
    return history


@pytest.fixture
def mock_agent_container(mock_run_agent: MagicMock, mock_history: MagicMock) -> MagicMock:
    """Mock de AgentRuntime con run_agent e history."""
    container = MagicMock()
    container.run_agent = mock_run_agent
    container.history = mock_history
    # scope_registry para in-flight-message-injection — try_mark_busy=True
    # significa "scope libre", el camino normal corre execute() como antes.
    container.scope_registry = MagicMock()
    container.scope_registry.try_mark_busy = AsyncMock(return_value=True)
    container.scope_registry.mark_idle = AsyncMock(return_value=None)
    # record_user_message solo se llama en el branch busy — no se ejecuta en
    # los tests pero el mock evita TypeError si algún test futuro lo dispara.
    mock_history.record_user_message = AsyncMock(return_value=None)
    # Sin bloque ``channels.cli`` declarado: el ``user_id``/``context_id`` del
    # turno cae al ``session_id``. Explícito porque los bloques de canal ya no
    # son dicts crudos — sin esto el MagicMock devolvería un mock como identidad.
    container.agent_config.channels = {}
    return container


@pytest.fixture
def mock_app_container(mock_agent_container: MagicMock) -> MagicMock:
    """Mock de AppContainer con agents dict."""
    app_container = MagicMock()
    app_container.agents = {"dev": mock_agent_container}
    return app_container


@pytest.fixture
def chat_app(mock_app_container: MagicMock):
    """FastAPI app del admin server con agent 'dev' registrado."""
    return create_admin_app(mock_app_container, admin_auth_key="clave-test")


VALID_KEY = {"X-Admin-Key": "clave-test"}
TURN_BODY = {
    "agent_id": "dev",
    "session_id": "550e8400-e29b-41d4-a716-446655440000",
    "message": "hola",
}


# ---------------------------------------------------------------------------
# POST /admin/chat/turn — happy path (5.1)
# ---------------------------------------------------------------------------


async def test_post_turn_happy_path(chat_app, mock_run_agent) -> None:
    """POST /turn con datos válidos → 200 con reply."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=TURN_BODY, headers=VALID_KEY)
    assert resp.status_code == 200
    data = resp.json()
    assert data["reply"] == "Hola, ¿en qué te ayudo?"
    assert data["agent_id"] == "dev"
    assert data["session_id"] == TURN_BODY["session_id"]
    mock_run_agent.execute.assert_awaited_once_with(
        "hola",
        intermediate_sink=ANY,
        ctx=ANY,
        channel="",
        chat_id="",
        identity=None,
        is_operator=True,
    )


async def test_post_turn_is_operator_turn(chat_app, mock_run_agent) -> None:
    """D3 (config-set-efimero): quien tiene la admin key ya puede editar la config y
    recargar el daemon, así que el turno de REST/CLI es de operador."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post(
            "/admin/chat/turn",
            json={**TURN_BODY, "channel": "telegram", "chat_id": "-100"},
            headers=VALID_KEY,
        )
    assert resp.status_code == 200
    assert mock_run_agent.execute.await_args.kwargs["is_operator"] is True


async def test_post_task_is_operator_turn(chat_app, mock_run_agent) -> None:
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/task", json=TASK_BODY, headers=VALID_KEY)
    assert resp.status_code == 200
    assert mock_run_agent.execute.await_args.kwargs["is_operator"] is True


async def test_post_turn_scope_busy_persists_and_returns_ack(
    chat_app, mock_run_agent, mock_agent_container, mock_history
) -> None:
    """Scope ocupado (try_mark_busy=False) → no se llama execute(); se persiste
    el mensaje vía record_user_message y se devuelve un ACK al cliente.

    Verifica la rama in-flight-message-injection del routing: cuando el agente
    está procesando otro turno, el mensaje nuevo se incorpora a history para
    que el loop activo lo drene entre iteraciones, en vez de disparar un
    segundo turno en paralelo.
    """
    # Forzar el caso "scope ocupado".
    mock_agent_container.scope_registry.try_mark_busy = AsyncMock(return_value=False)

    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=TURN_BODY, headers=VALID_KEY)

    assert resp.status_code == 200
    data = resp.json()
    # ACK al cliente (texto exacto definido en chat.py).
    assert "incorpor" in data["reply"].lower()
    # execute() NO se llamó — esa es la garantía clave del feature.
    mock_run_agent.execute.assert_not_called()
    # El mensaje SÍ se persistió en history para que el loop activo lo drene.
    mock_history.record_user_message.assert_awaited_once_with("hola", "", "")
    # mark_idle NO se llamó porque NO adquirimos el slot (lo tiene el turno
    # en curso, que lo liberará en su propio finally).
    mock_agent_container.scope_registry.mark_idle.assert_not_called()


# ---------------------------------------------------------------------------
# POST /admin/chat/turn — sin auth (5.1)
# ---------------------------------------------------------------------------


async def test_post_turn_without_auth_401(chat_app) -> None:
    """POST /turn sin X-Admin-Key → 401."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=TURN_BODY)
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# POST /admin/chat/turn — agente inválido (5.1)
# ---------------------------------------------------------------------------


async def test_post_turn_invalid_agent_404(chat_app) -> None:
    """POST /turn con agent_id inexistente → 404 con error_code agent_not_found."""
    body = {**TURN_BODY, "agent_id": "ghost"}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=body, headers=VALID_KEY)
    assert resp.status_code == 404
    data = resp.json()
    assert data["detail"]["error_code"] == "agent_not_found"


# ---------------------------------------------------------------------------
# POST /admin/chat/turn — payload inválido (5.1)
# ---------------------------------------------------------------------------


async def test_post_turn_without_session_id_422(chat_app) -> None:
    """POST /turn sin session_id → 422 (validación Pydantic)."""
    body = {"agent_id": "dev", "message": "hola"}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=body, headers=VALID_KEY)
    assert resp.status_code == 422


async def test_post_turn_empty_message_422(chat_app) -> None:
    """POST /turn con message vacío → 422."""
    body = {**TURN_BODY, "message": ""}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=body, headers=VALID_KEY)
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# POST /admin/chat/turn — error interno (5.1)
# ---------------------------------------------------------------------------


async def test_post_turn_internal_error_500(chat_app, mock_run_agent) -> None:
    """POST /turn cuando execute() lanza excepción → 500."""
    mock_run_agent.execute.side_effect = RuntimeError("LLM falló")
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=TURN_BODY, headers=VALID_KEY)
    assert resp.status_code == 500
    data = resp.json()
    assert data["detail"]["error_code"] == "internal_error"


# ---------------------------------------------------------------------------
# POST /admin/chat/turn — ChannelContext (5.2)
# ---------------------------------------------------------------------------


async def test_post_turn_passes_ctx_to_execute(
    chat_app, mock_agent_container, mock_run_agent
) -> None:
    """POST /turn pasa ctx=ChannelContext("cli", session_id) a execute().

    El contexto viaja con la llamada — no hay estado compartido en el container.
    El scope va explícito en ""/"" para preservar el historial legacy del admin
    (no se deriva de ctx hasta decidir la semántica de scope de esta superficie).
    """
    session_id = TURN_BODY["session_id"]
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        await ac.post("/admin/chat/turn", json=TURN_BODY, headers=VALID_KEY)

    kwargs = mock_run_agent.execute.await_args.kwargs
    passed_ctx = kwargs["ctx"]
    assert passed_ctx.channel_type == "cli"
    assert passed_ctx.user_id == session_id
    # Scope legacy explícito — no derivado de ctx
    assert kwargs["channel"] == ""
    assert kwargs["chat_id"] == ""


# ---------------------------------------------------------------------------
# POST /admin/chat/turn — channel/chat_id explícitos
# ---------------------------------------------------------------------------


async def test_post_turn_with_channel_and_chat_id(chat_app, mock_run_agent) -> None:
    """POST /turn con channel+chat_id → ctx usa ese channel_type y scope real."""
    body = {
        **TURN_BODY,
        "channel": "telegram",
        "chat_id": "-1001234",
    }
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=body, headers=VALID_KEY)

    assert resp.status_code == 200
    kwargs = mock_run_agent.execute.await_args.kwargs
    assert kwargs["ctx"].channel_type == "telegram"
    assert kwargs["ctx"].chat_id == "-1001234"
    assert kwargs["channel"] == "telegram"
    assert kwargs["chat_id"] == "-1001234"


async def test_post_turn_channel_without_chat_id_422(chat_app) -> None:
    """POST /turn con channel pero sin chat_id → 422 (both-or-none)."""
    body = {**TURN_BODY, "channel": "telegram"}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=body, headers=VALID_KEY)
    assert resp.status_code == 422


async def test_post_turn_chat_id_without_channel_422(chat_app) -> None:
    """POST /turn con chat_id pero sin channel → 422 (both-or-none)."""
    body = {**TURN_BODY, "chat_id": "-1001234"}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=body, headers=VALID_KEY)
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# GET /admin/chat/history — happy path (5.3)
# ---------------------------------------------------------------------------


async def test_get_history_happy(chat_app, mock_run_agent, mock_history) -> None:
    """GET /history con agente válido → 200 con mensajes (incluyendo timestamp)."""
    from datetime import datetime

    msgs = [
        Message(role=Role.USER, content="hola", timestamp=datetime(2026, 1, 1, 12, 0)),
        Message(role=Role.ASSISTANT, content="¡hola!", timestamp=datetime(2026, 1, 1, 12, 1)),
    ]
    mock_history.get_history.return_value = msgs
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.get("/admin/chat/history", params={"agent_id": "dev"}, headers=VALID_KEY)
    assert resp.status_code == 200
    data = resp.json()
    assert data["agent_id"] == "dev"
    assert len(data["messages"]) == 2
    assert data["messages"][0]["role"] == "user"
    assert data["messages"][0]["content"] == "hola"
    assert data["messages"][1]["role"] == "assistant"
    # Correction 1: timestamp debe estar presente en la respuesta
    assert "timestamp" in data["messages"][0]
    assert data["messages"][0]["timestamp"] is not None
    assert "timestamp" in data["messages"][1]


async def test_get_history_empty(chat_app, mock_run_agent, mock_history) -> None:
    """GET /history con agente sin mensajes → 200 con lista vacía."""
    mock_history.get_history.return_value = []
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.get("/admin/chat/history", params={"agent_id": "dev"}, headers=VALID_KEY)
    assert resp.status_code == 200
    data = resp.json()
    assert data["messages"] == []


async def test_get_history_invalid_agent_404(chat_app) -> None:
    """GET /history con agent_id desconocido → 404."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.get("/admin/chat/history", params={"agent_id": "ghost"}, headers=VALID_KEY)
    assert resp.status_code == 404


async def test_get_history_without_auth_401(chat_app) -> None:
    """GET /history sin X-Admin-Key → 401."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.get("/admin/chat/history", params={"agent_id": "dev"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# DELETE /admin/chat/history — happy path (5.4)
# ---------------------------------------------------------------------------


async def test_delete_history_happy(chat_app, mock_run_agent, mock_history) -> None:
    """DELETE /history con agente válido → 204."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.delete("/admin/chat/history", params={"agent_id": "dev"}, headers=VALID_KEY)
    assert resp.status_code == 204
    mock_history.clear_history.assert_awaited_once()


async def test_delete_history_invalid_agent_404(chat_app) -> None:
    """DELETE /history con agent_id desconocido → 404."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.delete(
            "/admin/chat/history", params={"agent_id": "ghost"}, headers=VALID_KEY
        )
    assert resp.status_code == 404


async def test_delete_history_without_auth_401(chat_app) -> None:
    """DELETE /history sin X-Admin-Key → 401."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.delete("/admin/chat/history", params={"agent_id": "dev"})
    assert resp.status_code == 401


async def test_get_history_empty_after_delete(chat_app, mock_run_agent, mock_history) -> None:
    """Después de DELETE, GET history devuelve lista vacía (fresh turn after DELETE)."""
    mock_history.get_history.return_value = []
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        del_resp = await ac.delete(
            "/admin/chat/history", params={"agent_id": "dev"}, headers=VALID_KEY
        )
        get_resp = await ac.get(
            "/admin/chat/history", params={"agent_id": "dev"}, headers=VALID_KEY
        )
    assert del_resp.status_code == 204
    assert get_resp.status_code == 200
    assert get_resp.json()["messages"] == []


# ---------------------------------------------------------------------------
# POST /admin/chat/task — oneshot ephemeral con scope opcional (channel/chat_id)
# ---------------------------------------------------------------------------


TASK_BODY = {
    "agent_id": "dev",
    "message": "generá un saludo",
}


async def test_post_task_happy_path_without_scope(chat_app, mock_run_agent) -> None:
    """POST /task sin channel/chat_id → 200 y execute() recibe ephemeral=True sin scope explícito."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/task", json=TASK_BODY, headers=VALID_KEY)
    assert resp.status_code == 200
    data = resp.json()
    assert data["agent_id"] == "dev"
    mock_run_agent.execute.assert_awaited_once()
    call_kwargs = mock_run_agent.execute.call_args.kwargs
    assert call_kwargs.get("ephemeral") is True
    # Sin scope → execute no recibe channel/chat_id (o los recibe como string vacío default)
    assert call_kwargs.get("channel", "") == ""
    assert call_kwargs.get("chat_id", "") == ""


async def test_post_task_with_full_scope(chat_app, mock_run_agent) -> None:
    """POST /task con channel + chat_id → execute() los recibe propagados."""
    body = {**TASK_BODY, "channel": "telegram", "chat_id": "-1001582404077"}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/task", json=body, headers=VALID_KEY)
    assert resp.status_code == 200
    call_kwargs = mock_run_agent.execute.call_args.kwargs
    assert call_kwargs["channel"] == "telegram"
    assert call_kwargs["chat_id"] == "-1001582404077"
    assert call_kwargs["ephemeral"] is True


async def test_post_task_chat_id_without_channel_fails_422(chat_app, mock_run_agent) -> None:
    """POST /task con chat_id pero sin channel → 422 (Pydantic validator). NO invoca execute."""
    body = {**TASK_BODY, "chat_id": "-1001582404077"}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/task", json=body, headers=VALID_KEY)
    assert resp.status_code == 422
    mock_run_agent.execute.assert_not_called()


async def test_post_task_channel_without_chat_id_fails_422(chat_app, mock_run_agent) -> None:
    """POST /task con channel pero sin chat_id → 422 (PR1: both-or-none). NO invoca execute."""
    body = {**TASK_BODY, "channel": "telegram"}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/task", json=body, headers=VALID_KEY)
    assert resp.status_code == 422
    mock_run_agent.execute.assert_not_called()


async def test_post_task_without_auth_401(chat_app) -> None:
    """POST /task sin X-Admin-Key → 401."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/task", json=TASK_BODY)
    assert resp.status_code == 401


async def test_post_task_invalid_agent_404(chat_app) -> None:
    """POST /task con agent_id inexistente → 404."""
    body = {**TASK_BODY, "agent_id": "ghost"}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/task", json=body, headers=VALID_KEY)
    assert resp.status_code == 404


async def test_post_task_empty_message_422(chat_app) -> None:
    """POST /task con message vacío → 422."""
    body = {**TASK_BODY, "message": ""}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/task", json=body, headers=VALID_KEY)
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Correction 2 — GET /admin/agents
# ---------------------------------------------------------------------------


async def test_list_agents_happy(chat_app) -> None:
    """GET /admin/agents → 200 con lista de agentes registrados."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.get("/admin/agents", headers=VALID_KEY)
    assert resp.status_code == 200
    data = resp.json()
    assert "agents" in data
    assert "dev" in data["agents"]


async def test_list_agents_without_auth_401(chat_app) -> None:
    """GET /admin/agents sin X-Admin-Key → 401."""
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.get("/admin/agents")
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# POST /admin/chat/turn — identidad del CLI (user-data-layout)
# ---------------------------------------------------------------------------


def _with_cli_user(container: MagicMock, slug: str) -> None:
    from inaki.channels.cli.config import CliChannelConfig

    container.agent_config.channels = {"cli": CliChannelConfig(user=slug)}


async def test_post_turn_cli_user_is_the_turn_identity(
    chat_app, mock_agent_container, mock_run_agent
) -> None:
    """``channels.cli.user`` es el slug de un usuario: el turno del CLI se une a lo que
    el agente sabe de esa persona por Telegram y gateway."""
    from inaki.shared.identity import IdentityScope

    _with_cli_user(mock_agent_container, "alberto")
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        resp = await ac.post("/admin/chat/turn", json=TURN_BODY, headers=VALID_KEY)

    assert resp.status_code == 200
    kwargs = mock_run_agent.execute.await_args.kwargs
    assert kwargs["identity"] == IdentityScope("user", "alberto")
    assert kwargs["ctx"].user_id == "alberto"
    assert kwargs["channel"] == ""
    assert kwargs["chat_id"] == ""


async def test_post_turn_without_cli_user_has_no_identity(chat_app, mock_run_agent) -> None:
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        await ac.post("/admin/chat/turn", json=TURN_BODY, headers=VALID_KEY)

    assert mock_run_agent.execute.await_args.kwargs.get("identity") is None


async def test_post_turn_explicit_scope_keeps_its_own_identity(
    chat_app, mock_agent_container, mock_run_agent
) -> None:
    """Con un scope explícito (``channel``+``chat_id``) el turno es de ESA conversación:
    el kernel usa la identidad guardada de ella, no la del operador del CLI."""
    _with_cli_user(mock_agent_container, "alberto")
    body = {**TURN_BODY, "channel": "telegram", "chat_id": "-1001234"}
    async with AsyncClient(transport=ASGITransport(app=chat_app), base_url="http://test") as ac:
        await ac.post("/admin/chat/turn", json=body, headers=VALID_KEY)

    assert mock_run_agent.execute.await_args.kwargs.get("identity") is None
