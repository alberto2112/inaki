"""Router del admin REST server — endpoints globales del daemon."""

from __future__ import annotations

import asyncio
import dataclasses
import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from inaki.channels.rest.routers.deps import check_admin_auth, resolve_agent
from inaki.channels.rest.schemas import (
    AgentInfoResponse,
    AgentsResponse,
    ChannelStatusItem,
    ConsolidateRequest,
    ConsolidateResponse,
    DaemonReloadResponse,
    DaemonStatusResponse,
    HealthResponse,
    InspectRequest,
    SchedulerReloadResponse,
    SchedulerRunRequest,
    SchedulerRunResponse,
)
from inaki.kernel.ports.channel_port import IChannel
from inaki.shared.errors import TaskNotFoundError

logger = logging.getLogger(__name__)

router = APIRouter()

_CHANNEL_STATUS_TIMEOUT_SECONDS = 8.0
"""Tope por canal: por debajo del timeout del cliente, así uno colgado no tapa a los demás."""


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse()


@router.get(
    "/admin/status",
    response_model=DaemonStatusResponse,
    dependencies=[Depends(check_admin_auth)],
)
async def daemon_status(request: Request) -> DaemonStatusResponse:
    """El estado de cada canal del daemon, contado por el propio canal."""
    channels = request.app.state.app_container.channels
    items = await asyncio.gather(*(_channel_status(channel) for channel in channels))
    return DaemonStatusResponse(channels=list(items))


async def _channel_status(channel: IChannel) -> ChannelStatusItem:
    """``unknown`` si el canal no informa o si preguntarle falla (sin el texto del error)."""
    detail = None
    try:
        status = await asyncio.wait_for(channel.status(), _CHANNEL_STATUS_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 — un canal roto no tapa a los demás
        logger.warning("El canal '%s' no pudo informar su estado: %s", channel.name, type(exc))
        status, detail = None, f"no pudo informar su estado ({type(exc).__name__})"
    if status is None:
        return ChannelStatusItem(channel=channel.name, agents=[], state="unknown", detail=detail)
    return ChannelStatusItem(
        channel=status.name,
        agents=list(status.agents),
        state=status.state.value,
        detail=status.detail,
    )


@router.get(
    "/admin/agents",
    response_model=AgentsResponse,
    dependencies=[Depends(check_admin_auth)],
)
async def list_agents(request: Request) -> AgentsResponse:
    """Lista los agentes registrados en el daemon.

    Retorna la lista de IDs de agentes disponibles para chat y otras operaciones.
    """
    app_container = request.app.state.app_container
    return AgentsResponse(agents=list(app_container.agents.keys()))


@router.get(
    "/admin/agent/info",
    response_model=AgentInfoResponse,
    dependencies=[Depends(check_admin_auth)],
)
async def agent_info(agent_id: str, request: Request) -> AgentInfoResponse:
    """Metadata de un agente (id, name, description).

    Porteado del ``GET /info`` de la superficie REST per-agente eliminada.
    """
    agent_container = resolve_agent(request, agent_id)
    info = agent_container.run_agent.get_agent_info()
    return AgentInfoResponse(id=info.id, name=info.name, description=info.description)


@router.post(
    "/scheduler/reload",
    response_model=SchedulerReloadResponse,
    dependencies=[Depends(check_admin_auth)],
)
async def scheduler_reload(request: Request) -> SchedulerReloadResponse:
    # invalidate() es síncrono: solo levanta el Event que despierta al loop.
    request.app.state.app_container.scheduler.service.invalidate()
    return SchedulerReloadResponse()


@router.post(
    "/scheduler/run",
    response_model=SchedulerRunResponse,
    dependencies=[Depends(check_admin_auth)],
)
async def scheduler_run(body: SchedulerRunRequest, request: Request) -> SchedulerRunResponse:
    """Dispara una tarea on-demand, fuera de su agenda (NO destructivo).

    Pensado para testear: ejecuta el trigger una vez sin tocar el estado de
    scheduling (status/next_run/executions_remaining). 404 si la tarea no existe;
    ``success=False`` en el body si el trigger ejecutó pero falló.
    """
    scheduler_service = request.app.state.app_container.scheduler.service
    try:
        result = await scheduler_service.run_task_now(body.task_id)
    except TaskNotFoundError:
        raise HTTPException(status_code=404, detail=f"Task {body.task_id} not found")
    return SchedulerRunResponse(
        task_id=result.task_id,
        success=result.success,
        output=result.output,
        error=result.error,
    )


@router.post(
    "/admin/reload",
    response_model=DaemonReloadResponse,
    dependencies=[Depends(check_admin_auth)],
)
async def daemon_reload(request: Request) -> DaemonReloadResponse:
    """Reinicia el daemon in-place: cierra todos los canales, recarga config y vuelve a levantar.

    Endpoint asíncrono — devuelve 200 inmediatamente y el reload ocurre en background.
    El cliente HTTP que llama (CLI, Telegram bot) puede perder la conexión cuando el
    admin server se reinicie; eso es esperado.

    Es el reload MANUAL: descarta los overrides de runtime (``config set``) y los
    devuelve en ``overrides_descartados``. La UI web de config usa este mismo
    endpoint (botón "Recargar daemon") y descarta igual, aunque no muestre el campo.
    """
    reloader = request.app.state.app_container.reloader
    discarded = reloader.request_reload()
    logger.info(
        "Reload solicitado vía POST /admin/reload (overrides de runtime descartados: %d)",
        len(discarded),
    )
    return DaemonReloadResponse(overrides_descartados=discarded)


@router.post("/inspect", dependencies=[Depends(check_admin_auth)])
async def inspect_endpoint(body: InspectRequest, request: Request) -> dict:
    app_container = request.app.state.app_container
    agents = app_container.agents
    if body.agent_id not in agents:
        raise HTTPException(
            status_code=404,
            detail=f"Agente '{body.agent_id}' no encontrado. Disponibles: {list(agents.keys())}",
        )
    agent_container = agents[body.agent_id]
    result = await agent_container.run_agent.inspect(body.mensaje)
    return dataclasses.asdict(result)


@router.post(
    "/consolidate",
    response_model=ConsolidateResponse,
    dependencies=[Depends(check_admin_auth)],
)
async def consolidate_endpoint(
    request: Request,
    body: ConsolidateRequest | None = None,
) -> ConsolidateResponse:
    """Consolida la memoria de un agente o de todos.

    Con ``agent_id`` en el body consolida SOLO ese agente (404 si no existe,
    503 si tiene ``memories.consolidation.enabled: false``). Sin body o sin ``agent_id``,
    consolida todos los agentes (comportamiento original).
    """
    if body is not None and body.agent_id is not None:
        agent_container = resolve_agent(request, body.agent_id)
        if agent_container.consolidate_memory is None:
            # Consolidación apagada es una config esperada, no un error interno
            # → 503 (Service Unavailable), igual que la superficie per-agente.
            raise HTTPException(
                status_code=503,
                detail=(
                    f"El agente '{body.agent_id}' no tiene 'memories.consolidation.enabled: true' "
                    "en su config — consolidate no está disponible."
                ),
            )
        result = await agent_container.consolidate_memory.execute()
        return ConsolidateResponse(resultado=result)

    app_container = request.app.state.app_container
    result = await app_container.consolidate_all.execute()
    return ConsolidateResponse(resultado=result)
