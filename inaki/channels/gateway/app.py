"""La app FastAPI del canal: ``/v1/*``. NUNCA monta ``/admin``.

Todo error sale como ``{"error": "<clase>", "detalle": "<texto>"}`` con la clase estable
(la app decide por ``error``, no por el texto) y NUNCA con ``str(exc)`` crudo.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from inaki import __version__
from inaki.channels.gateway.auth import (
    CHANNEL,
    Authenticated,
    Authenticator,
    UnauthenticatedError,
    generate_device_id,
    generate_device_token,
    hash_token,
)
from inaki.channels.gateway.avatar_routes import register_avatar_routes
from inaki.channels.gateway.ephemeral_attachments import EphemeralStore
from inaki.channels.gateway.deletion import TURN_WAIT_SECONDS, DeletionService
from inaki.channels.gateway.devices import DeviceHub
from inaki.channels.gateway.ephemerals import EphemeralManager
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import FileStore, SqliteFiles
from inaki.channels.gateway.folder_routes import register_folder_routes
from inaki.channels.gateway.folders import FolderService, SqliteFolders
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.commands import Reloader, SlashCommands
from inaki.channels.gateway.media import MediaService
from inaki.channels.gateway.rewind import RewindService
from inaki.channels.gateway.withdraw import WithdrawService
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.rate_limit import IpLimiter
from inaki.channels.gateway.device_routes import register_device_routes
from inaki.channels.gateway.ephemeral_routes import register_ephemeral_routes
from inaki.channels.gateway.file_routes import register_file_routes
from inaki.channels.gateway.session_routes import register_session_routes
from inaki.channels.gateway.instructions import SessionInstructions
from inaki.channels.gateway.service import SessionService
from inaki.channels.gateway.sessions import SqliteSessions
from inaki.channels.gateway.store import SqliteDevices
from inaki.channels.gateway.turn_devices import SqliteChatDevices
from inaki.channels.gateway.turns import TurnManager
from inaki.kernel.domain.identity import ResolvedUser
from inaki.kernel.ports.agent_avatar_port import IAgentAvatars
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.shared.errors import (
    AgentNotFoundError,
    InvalidTokenError,
    RedemptionsExhaustedError,
)

logger = logging.getLogger(__name__)

CAPABILITIES = (
    "client_message_id",
    "message_queue",
    "folders",
    "device_toolsets",
    "device_removal",
)
"""Lo que este servidor acepta y uno anterior rechaza: la app lo mira antes de usarlo."""
PAIR_LIMIT_PER_MINUTE = 10
PAIR_FAILURES_PER_IP = 5
"""Canjes fallidos por IP y por hora. La identidad acota los fallos POR PUERTA, pero acá
cada intento estrena un ``device_id``: sin este tope su contador nunca subiría."""
PAIR_FAILURES_GLOBAL = 30
"""Canjes fallidos por hora en TOTAL: frena a quien rota de IP. Emparejar es raro; un
ataque deja el emparejamiento en pausa una hora, no expone tokens."""
"""Tope fijo de ``/v1/pair`` por IP: encima del límite de canjes fallidos de la identidad."""


def _error(status: int, error: str, detail: str, **headers: str) -> JSONResponse:
    return JSONResponse(
        {"error": error, "detalle": detail}, status_code=status, headers=headers or None
    )


class PairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_registro: str = Field(min_length=1, max_length=512)
    nombre_dispositivo: str = Field(min_length=1, max_length=100)


_ALL = "*"
"""Clave del contador global de canjes fallidos."""


def client_ip(request: Request, *, trust_cf: bool = True) -> str:
    """``CF-Connecting-IP`` si viene y se confía en ella (cloudflared local), si no el socket.

    Con el listener en una interfaz pública la cabecera la pone cualquiera:
    ``confiar_cf=False`` la ignora.
    """
    cf = request.headers.get("CF-Connecting-IP") if trust_cf else None
    if cf and cf.strip():
        return cf.strip()
    return request.client.host if request.client else "desconocida"


def _user_json(user: ResolvedUser) -> dict[str, str]:
    return {"id": user.user_id, "nombre": user.name, "rol": user.role.value}


def _avatar_versions(avatars: IAgentAvatars | None, agent_ids: list[str]) -> dict[str, str | None]:
    """La versión del avatar de cada agente (``None`` si no hay, o sin carpeta)."""
    versions: dict[str, str | None] = {}
    for agent_id in agent_ids:
        try:
            versions[agent_id] = avatars.version(agent_id) if avatars is not None else None
        except AgentNotFoundError:
            versions[agent_id] = None
    return versions


async def _agents_json(
    user: ResolvedUser, agents: Mapping[str, ReachableAgent], avatars: IAgentAvatars | None
) -> list[dict[str, str | None]]:
    """Agentes con el canal activo Y el usuario tiene permitidos, ordenados por id.

    Leer la versión del avatar es E/S síncrona de un fichero pequeño por agente: va a un
    hilo para no frenar el loop.
    """
    visible = [agent_id for agent_id in sorted(agents) if user.allows(agent_id)]
    versions = await asyncio.to_thread(_avatar_versions, avatars, visible)
    result: list[dict[str, str | None]] = []
    for agent_id in visible:
        cfg = agents[agent_id].agent_config
        result.append(
            {
                "id": cfg.id,
                "nombre": cfg.name,
                "descripcion": cfg.description,
                "avatar": versions[agent_id],
            }
        )
    return result


def create_app(
    *,
    store: SqliteDevices,
    identity_gate: IIdentityGate,
    agents: Mapping[str, ReachableAgent],
    rate_limit_per_minute: int,
    pair_limit_per_minute: int = PAIR_LIMIT_PER_MINUTE,
    pair_failures_per_ip: int = PAIR_FAILURES_PER_IP,
    pair_failures_global: int = PAIR_FAILURES_GLOBAL,
    sessions: SqliteSessions | None = None,
    hub: EventHub | None = None,
    service: SessionService | None = None,
    instructions: SessionInstructions | None = None,
    turns: TurnManager | None = None,
    ephemerals: EphemeralManager | None = None,
    devices: DeviceHub | None = None,
    chat_devices: SqliteChatDevices | None = None,
    sse_heartbeat_seconds: float = 20,
    file_store: FileStore | None = None,
    max_upload_mb: int = 50,
    delete_wait: float = TURN_WAIT_SECONDS,
    trust_cf_connecting_ip: bool = True,
    reloader: Reloader | None = None,
    avatars: IAgentAvatars | None = None,
) -> FastAPI:
    """Construye la app ``/v1``. ``agentes`` son SOLO los que tienen activo ``channels.gateway``."""
    if not agents:
        raise ValueError("El canal gateway necesita al menos un agente que declare el canal.")

    app = FastAPI(title="Inaki Gateway", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    # Por defecto comparten ``gateway.db`` con los dispositivos; el canal inyecta los suyos
    # para poder parar el hub y su purga en ``stop()``.
    sessions = sessions or SqliteSessions(store.path)
    hub = hub or EventHub(sessions, retention_hours=72)
    service = service or SessionService(sessions, hub)
    instructions = instructions or SessionInstructions(
        sessions, {agent_id: a.history_store for agent_id, a in agents.items()}
    )
    file_store = file_store or FileStore(SqliteFiles(store.path))
    turns = turns or TurnManager(sessions=sessions, hub=hub, agents=agents, files=file_store.files)
    ephemerals = ephemerals or EphemeralManager(
        agents=agents, file_store=EphemeralStore(), sse_heartbeat_seconds=sse_heartbeat_seconds
    )
    app.state.ephemerals = ephemerals
    devices = devices or DeviceHub(hub, store=store)
    chat_devices = chat_devices or SqliteChatDevices(sessions)
    app.state.devices = devices
    app.state.sessions = sessions
    app.state.file_store = file_store
    app.state.files = file_store.files
    app.state.hub = hub
    app.state.turns = turns
    authenticator = Authenticator(store, identity_gate, on_removed=devices.clear)
    global_limit = IpLimiter(rate_limit_per_minute)
    pair_limit = IpLimiter(pair_limit_per_minute)
    failures_per_ip = IpLimiter(pair_failures_per_ip, window=3600.0)
    global_failures = IpLimiter(pair_failures_global, window=3600.0)
    # ``redeem`` exige un ``agent_id``, y solo lo usa para elegir qué agente entrega el
    # aviso "nueva puerta vinculada" a las otras puertas del usuario. Cualquiera de los
    # con el canal activo sirve: tomamos el primero por orden para que sea determinista.
    warning_agent = sorted(agents)[0]

    @app.middleware("http")
    async def _rate_limit(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        ip = client_ip(request, trust_cf=trust_cf_connecting_ip)
        if not global_limit.allow(ip):
            return _error(
                429,
                "limite_excedido",
                "Demasiadas peticiones: reintentá en unos segundos.",
                **{"Retry-After": str(global_limit.seconds_to_retry(ip))},
            )
        if request.url.path == "/v1/pair" and not pair_limit.allow(ip):
            return _error(
                429,
                "limite_excedido",
                "Demasiados intentos de emparejar: reintentá en unos minutos.",
                **{"Retry-After": str(pair_limit.seconds_to_retry(ip))},
            )
        return await call_next(request)

    @app.exception_handler(ErrorApi)
    async def _h_error_api(_: Request, exc: ErrorApi) -> JSONResponse:
        # La forma estable ``{error, detalle}`` más los campos extra del error (``pendientes``).
        return JSONResponse(
            {"error": exc.error, "detalle": exc.detail, **exc.extra}, status_code=exc.status
        )

    @app.exception_handler(UnauthenticatedError)
    async def _h_unauthenticated(_: Request, exc: UnauthenticatedError) -> JSONResponse:
        return _error(
            401, "no_autenticado", str(exc), **{"WWW-Authenticate": "Bearer"}
        )  # mensaje propio, escrito arriba: nunca el de una excepción ajena

    @app.exception_handler(StarletteHTTPException)
    async def _h_http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        if exc.status_code == 404:
            return _error(404, "no_encontrado", "La ruta no existe.")
        if exc.status_code == 405:
            return _error(405, "metodo_no_permitido", "Método no permitido para esta ruta.")
        return _error(exc.status_code, "error_http", "La petición no se pudo atender.")

    @app.exception_handler(RequestValidationError)
    async def _h_validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Solo campo y motivo: el ``input`` echado podría ser un token.
        fields = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'] if p != 'body')}: {e['msg']}" for e in exc.errors()
        )
        return _error(422, "solicitud_invalida", fields or "El cuerpo de la petición no es válido.")

    @app.exception_handler(Exception)
    async def _h_unexpected(_: Request, exc: Exception) -> JSONResponse:
        # El texto de la excepción no sale: solo su clase, al log del operador.
        logger.error("Error inesperado en el canal gateway: %s", type(exc).__name__, exc_info=exc)
        return _error(500, "error_interno", "Error interno del servidor.")

    async def authenticated(request: Request) -> Authenticated:
        return await authenticator.authenticate(request.headers.get("Authorization"))

    @app.post("/v1/pair")
    async def pair(body: PairRequest, request: Request) -> dict[str, Any]:
        ip = client_ip(request, trust_cf=trust_cf_connecting_ip)
        # Reservar el fallo ANTES del await (como la identidad): una ráfaga concurrente
        # no supera el tope mientras espera. Si el canje no fue un fallo, se libera.
        ip_mark = failures_per_ip.reserve(ip)
        global_mark = global_failures.reserve(_ALL) if ip_mark is not None else None
        if ip_mark is None or global_mark is None:
            if ip_mark is not None:
                failures_per_ip.release(ip, ip_mark)
            raise ErrorApi(429, "canjes_agotados", "Demasiados intentos fallidos: probá más tarde.")

        def _was_not_failure() -> None:
            failures_per_ip.release(ip, ip_mark)
            global_failures.release(_ALL, global_mark)

        device_id = generate_device_id()
        device_token = generate_device_token()
        # La fila se crea ANTES de canjear: si el canje falla se borra, y si el canje
        # sale bien nunca queda un vínculo sin su cerradura.
        await store.create(device_id, body.nombre_dispositivo, hash_token(device_token))
        try:
            user = await identity_gate.redeem(
                body.token_registro,
                CHANNEL,
                device_id,
                body.nombre_dispositivo,
                agent_id=warning_agent,
            )
        except InvalidTokenError:
            await store.delete(device_id)
            raise ErrorApi(
                401, "token_invalido", "El token de registro no existe, venció o ya se usó."
            ) from None
        except RedemptionsExhaustedError:
            _was_not_failure()  # ya lo contó la identidad
            await store.delete(device_id)
            raise ErrorApi(
                429, "canjes_agotados", "Demasiados intentos fallidos: probá más tarde."
            ) from None
        except BaseException:
            _was_not_failure()  # un fallo del almacén no se le cobra al cliente
            await store.delete(device_id)
            raise
        _was_not_failure()
        logger.info("Dispositivo emparejado: %s (usuario %s)", device_id, user.user_id)
        return {
            "token_dispositivo": device_token,
            "device_id": device_id,
            "usuario": _user_json(user),
            "agentes": await _agents_json(user, agents, avatars),
        }

    @app.get("/v1/me")
    async def me(auth: Authenticated = Depends(authenticated)) -> dict[str, Any]:
        return {
            "usuario": _user_json(auth.user),
            "agentes": await _agents_json(auth.user, agents, avatars),
            "capacidades": list(CAPABILITIES),
            "version": __version__,
        }

    register_session_routes(
        app,
        authenticated=authenticated,
        identity_gate=identity_gate,
        agents=agents,
        service=service,
        instructions=instructions,
        turns=turns,
        hub=hub,
        sse_heartbeat_seconds=sse_heartbeat_seconds,
        media=MediaService(
            agents=agents,
            file_store=file_store,
            turns=turns,
            commands=SlashCommands(agents, reloader),
        ),
        files=file_store.files,
        chat_devices=chat_devices,
        max_upload_mb=max_upload_mb,
        rewind=RewindService(
            sessions=sessions, files=file_store.files, hub=hub, turns=turns, agents=agents
        ),
        withdraw=WithdrawService(sessions=sessions, files=file_store.files, hub=hub, agents=agents),
        deletion=DeletionService(
            sessions=sessions,
            files=file_store.files,
            hub=hub,
            turns=turns,
            agents=agents,
            instructions=instructions,
            turn_wait=delete_wait,
        ),
    )
    register_folder_routes(
        app,
        authenticated=authenticated,
        agents=agents,
        service=FolderService(SqliteFolders(sessions), service, hub),
    )
    register_file_routes(app, authenticated=authenticated, files=file_store.files)
    register_ephemeral_routes(
        app, authenticated=authenticated, ephemerals=ephemerals, max_upload_mb=max_upload_mb
    )
    register_device_routes(
        app,
        authenticated=authenticated,
        central=devices,
        agents=agents,
        store=store,
        identity_gate=identity_gate,
        service=service,
        chat_devices=chat_devices,
    )
    if avatars is not None:
        register_avatar_routes(app, authenticated=authenticated, agents=agents, avatars=avatars)
    return app
