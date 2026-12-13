"""Router de chat admin — endpoints de conversación turn-based via REST.

Expone cuatro endpoints bajo /admin/chat/*:
  POST   /admin/chat/turn     — envía un turno de conversación
  POST   /admin/chat/task     — oneshot ephemeral (carga historial, no persiste)
  GET    /admin/chat/history  — obtiene el historial de un agente
  DELETE /admin/chat/history  — limpia el historial de un agente

Todos requieren X-Admin-Key (via check_admin_auth).
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from inaki.kernel.ports.channel_port import BufferingIntermediateSink
from inaki.kernel.turn_dispatch import dispatch_inbound_turn
from inaki.shared.identity import USER_CHANNEL, IdentityScope
from inaki.channels.rest.routers.deps import check_admin_auth, resolve_agent
from inaki.channels.rest.schemas import (
    ChatTurnRequest,
    ChatTurnResponse,
    HistoryMessage,
    HistoryResponse,
    TaskTurnRequest,
    TaskTurnResponse,
)
from inaki.shared.channel_context import ChannelContext

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# POST /admin/chat/turn
# ---------------------------------------------------------------------------


@router.post(
    "/turn",
    response_model=ChatTurnResponse,
    dependencies=[Depends(check_admin_auth)],
)
async def chat_turn(body: ChatTurnRequest, request: Request) -> ChatTurnResponse:
    """Envía un turno de conversación al agente y retorna la respuesta del asistente.

    Flujo (Design §A3):
      1. Validar auth (via Depends)
      2. Resolver AgentRuntime o 404
      3. Construir ChannelContext("cli", session_id)
      4. execute(ctx=...) — el contexto viaja con la llamada, sin estado compartido
      5. Retornar ChatTurnResponse
    """
    t0 = time.monotonic()
    logger.info(
        "chat_turn agent=%s session=%s msg_len=%d",
        body.agent_id,
        body.session_id,
        len(body.message),
    )

    agent_container = resolve_agent(request, body.agent_id)

    # ``es_operador=True`` (D3 de config-set-efimero): este router exige la admin key
    # (``check_admin_auth``), y quien la tiene ya puede invocar cualquier tool por el
    # gateway, editar todas las capas de config y recargar el daemon. El veredicto es
    # de ESTE canal (REST/CLI), no del contenido del turno.
    # Si el cliente declara channel/chat_id, el turno opera sobre ese scope real.
    # Sin ellos, channel_type="cli" + scope legacy ("", "") — backward-compatible.
    channel = body.channel if body.channel is not None else ""
    chat_id = body.chat_id if body.chat_id is not None else ""
    channel_type = body.channel if body.channel is not None else "cli"

    # ``channels.{cli}.user`` es el slug del usuario que habla por el CLI: el turno lleva
    # su identidad ``("user", slug)``, la MISMA que Telegram y el gateway, así que el
    # agente lo reconoce sea cual sea el canal (memoria caliente, digest, recuerdos).
    # Se usa también como ``user_id`` y puebla ``{{CHANNEL.USERNAME}}``. Con un scope
    # explícito del cliente el turno es de ESA conversación: el kernel usa la identidad
    # guardada de ella, no la del operador.
    cli_cfg = agent_container.agent_config.channels.get(channel_type)
    cli_user = getattr(cli_cfg, "user", None)
    identity = IdentityScope(USER_CHANNEL, cli_user) if cli_user and body.channel is None else None
    ctx = ChannelContext(
        channel_type=channel_type,
        user_id=cli_user or body.session_id,
        chat_id=chat_id or None,
        username=cli_user if cli_user else None,
    )
    sink = BufferingIntermediateSink()

    agent_id = agent_container.run_agent.get_agent_info().id
    scope = (agent_id, channel, chat_id)
    try:
        result = await dispatch_inbound_turn(
            scope_registry=agent_container.scope_registry,
            history=agent_container.history,
            scope=scope,
            message=body.message,
            execute=lambda: agent_container.run_agent.execute(
                body.message,
                intermediate_sink=sink,
                ctx=ctx,
                channel=channel,
                chat_id=chat_id,
                identity=identity,
                is_operator=True,
            ),
        )
        reply = result.reply
    except Exception as exc:
        duration_ms = int((time.monotonic() - t0) * 1000)
        logger.error(
            "chat_turn error agent=%s session=%s duration_ms=%d",
            body.agent_id,
            body.session_id,
            duration_ms,
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail={
                "error": str(exc),
                "error_code": "internal_error",
            },
        ) from exc

    duration_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        "chat_turn done agent=%s session=%s duration_ms=%d reply_len=%d",
        body.agent_id,
        body.session_id,
        duration_ms,
        len(reply),
    )

    return ChatTurnResponse(
        reply=reply,
        agent_id=body.agent_id,
        session_id=body.session_id,
        intermediates=sink.messages,
    )


# ---------------------------------------------------------------------------
# POST /admin/chat/task
# ---------------------------------------------------------------------------


@router.post(
    "/task",
    response_model=TaskTurnResponse,
    dependencies=[Depends(check_admin_auth)],
)
async def chat_task(body: TaskTurnRequest, request: Request) -> TaskTurnResponse:
    """Ejecuta una tarea oneshot: carga historial para contexto pero NO persiste el turno.

    Equivalente a chat/turn con ephemeral=True — el agente ve el historial
    previo pero el turno no queda registrado ni actualiza el estado sticky.
    """
    t0 = time.monotonic()
    logger.info("chat_task agent=%s msg_len=%d", body.agent_id, len(body.message))

    agent_container = resolve_agent(request, body.agent_id)
    sink = BufferingIntermediateSink()

    # Si vienen channel + chat_id (validados both-or-none por el schema), se propagan
    # al execute para cargar el historial del scope correcto. Si no vienen, defaults
    # del use case (channel="" / chat_id="") preservan el comportamiento legacy.
    channel = body.channel if body.channel is not None else ""
    chat_id = body.chat_id if body.chat_id is not None else ""

    try:
        reply = await agent_container.run_agent.execute(
            body.message,
            intermediate_sink=sink,
            ephemeral=True,
            channel=channel,
            chat_id=chat_id,
            is_operator=True,  # admin key: ver chat_turn
        )
    except Exception as exc:
        duration_ms = int((time.monotonic() - t0) * 1000)
        logger.error(
            "chat_task error agent=%s duration_ms=%d",
            body.agent_id,
            duration_ms,
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail={"error": str(exc), "error_code": "internal_error"},
        ) from exc

    duration_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        "chat_task done agent=%s duration_ms=%d reply_len=%d",
        body.agent_id,
        duration_ms,
        len(reply),
    )

    return TaskTurnResponse(reply=reply, agent_id=body.agent_id, intermediates=sink.messages)


# ---------------------------------------------------------------------------
# GET /admin/chat/history
# ---------------------------------------------------------------------------


@router.get(
    "/history",
    response_model=HistoryResponse,
    dependencies=[Depends(check_admin_auth)],
)
async def get_history(agent_id: str, request: Request) -> HistoryResponse:
    """Retorna el historial activo del agente en orden cronológico.

    Flujo (Design §A4):
      1. Validar auth (via Depends)
      2. Resolver AgentRuntime o 404
      3. Llamar history.get_history()
      4. Mapear a list[HistoryMessage]
      5. Retornar HistoryResponse
    """
    t0 = time.monotonic()
    logger.info("get_history agent=%s", agent_id)

    agent_container = resolve_agent(request, agent_id)
    messages = await agent_container.history.get_history()

    duration_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        "get_history done agent=%s duration_ms=%d count=%d",
        agent_id,
        duration_ms,
        len(messages),
    )

    return HistoryResponse(
        agent_id=agent_id,
        messages=[
            HistoryMessage(role=msg.role.value, content=msg.content, timestamp=msg.timestamp)
            for msg in messages
        ],
    )


# ---------------------------------------------------------------------------
# DELETE /admin/chat/history
# ---------------------------------------------------------------------------


@router.delete(
    "/history",
    status_code=204,
    dependencies=[Depends(check_admin_auth)],
)
async def clear_history(agent_id: str, request: Request) -> Response:
    """Limpia el historial activo del agente (afecta a todos los canales).

    Flujo (Design §A5):
      1. Validar auth (via Depends)
      2. Resolver AgentRuntime o 404
      3. Llamar history.clear_history()
      4. Retornar 204 No Content
    """
    t0 = time.monotonic()
    logger.info("clear_history agent=%s", agent_id)

    agent_container = resolve_agent(request, agent_id)
    await agent_container.history.clear_history()

    duration_ms = int((time.monotonic() - t0) * 1000)
    logger.info("clear_history done agent=%s duration_ms=%d", agent_id, duration_ms)

    return Response(status_code=204)
