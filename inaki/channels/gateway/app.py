"""La app FastAPI del canal: ``/v1/*``. NUNCA monta ``/admin``.

Todo error sale como ``{"error": "<clase>", "detalle": "<texto>"}`` con la clase estable
(la app decide por ``error``, no por el texto) y NUNCA con ``str(exc)`` crudo.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from inaki.channels.gateway.auth import (
    CANAL,
    Autenticado,
    Autenticador,
    NoAutenticadoError,
    generar_device_id,
    generar_token_dispositivo,
    hash_token,
)
from inaki.channels.gateway.adjuntos_efimeros import AlmacenEfimero
from inaki.channels.gateway.borrado import ESPERA_TURNO_SEGUNDOS, ServicioBorrado
from inaki.channels.gateway.dispositivos import CentralDeDispositivos
from inaki.channels.gateway.efimeros import GestorEfimeros
from inaki.channels.gateway.errores import ErrorApi
from inaki.channels.gateway.ficheros import AlmacenFicheros, SqliteFicheros
from inaki.channels.gateway.hub import HubEventos
from inaki.channels.gateway.media import ServicioMedia
from inaki.channels.gateway.ports import AgenteAlcanzable
from inaki.channels.gateway.ratelimit import LimitadorPorIp
from inaki.channels.gateway.rutas_dispositivo import registrar_rutas_dispositivo
from inaki.channels.gateway.rutas_efimeras import registrar_rutas_efimeras
from inaki.channels.gateway.rutas_ficheros import registrar_rutas_ficheros
from inaki.channels.gateway.rutas_sesiones import registrar_rutas_sesiones
from inaki.channels.gateway.servicio import ServicioSesiones
from inaki.channels.gateway.sesiones import SqliteSesiones
from inaki.channels.gateway.store import SqliteDispositivos
from inaki.channels.gateway.turnos import GestorTurnos
from inaki.kernel.domain.identity import UsuarioResuelto
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.shared.errors import CanjesAgotadosError, TokenInvalidoError

logger = logging.getLogger(__name__)

PAIR_LIMIT_POR_MINUTO = 10
PAIR_FALLIDOS_POR_IP = 5
"""Canjes fallidos por IP y por hora. La identidad acota los fallos POR PUERTA, pero acá
cada intento estrena un ``device_id``: sin este tope su contador nunca subiría."""
PAIR_FALLIDOS_GLOBAL = 30
"""Canjes fallidos por hora en TOTAL: frena a quien rota de IP. Emparejar es raro; un
ataque deja el emparejamiento en pausa una hora, no expone tokens."""
"""Tope fijo de ``/v1/pair`` por IP: encima del límite de canjes fallidos de la identidad."""


def _error(status: int, error: str, detalle: str, **headers: str) -> JSONResponse:
    return JSONResponse(
        {"error": error, "detalle": detalle}, status_code=status, headers=headers or None
    )


class PairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_registro: str = Field(min_length=1, max_length=512)
    nombre_dispositivo: str = Field(min_length=1, max_length=100)


_TODOS = "*"
"""Clave del contador global de canjes fallidos."""


def ip_del_cliente(request: Request, *, confiar_cf: bool = True) -> str:
    """``CF-Connecting-IP`` si viene y se confía en ella (cloudflared local), si no el socket.

    Con el listener en una interfaz pública la cabecera la pone cualquiera:
    ``confiar_cf=False`` la ignora.
    """
    cf = request.headers.get("CF-Connecting-IP") if confiar_cf else None
    if cf and cf.strip():
        return cf.strip()
    return request.client.host if request.client else "desconocida"


def _usuario_json(usuario: UsuarioResuelto) -> dict[str, str]:
    return {"id": usuario.usuario_id, "nombre": usuario.nombre, "rol": usuario.rol.value}


def _agentes_json(
    usuario: UsuarioResuelto, agentes: Mapping[str, AgenteAlcanzable]
) -> list[dict[str, str]]:
    """Agentes que declaran el canal Y el usuario tiene permitidos, ordenados por id."""
    resultado = []
    for agent_id in sorted(agentes):
        if not usuario.permite(agent_id):
            continue
        cfg = agentes[agent_id].agent_config
        resultado.append({"id": cfg.id, "nombre": cfg.name, "descripcion": cfg.description})
    return resultado


def create_app(
    *,
    store: SqliteDispositivos,
    identity_gate: IIdentityGate,
    agentes: Mapping[str, AgenteAlcanzable],
    rate_limit_per_minute: int,
    pair_limit_per_minute: int = PAIR_LIMIT_POR_MINUTO,
    pair_fallidos_por_ip: int = PAIR_FALLIDOS_POR_IP,
    pair_fallidos_global: int = PAIR_FALLIDOS_GLOBAL,
    sesiones: SqliteSesiones | None = None,
    hub: HubEventos | None = None,
    servicio: ServicioSesiones | None = None,
    turnos: GestorTurnos | None = None,
    efimeros: GestorEfimeros | None = None,
    dispositivos: CentralDeDispositivos | None = None,
    sse_heartbeat_seconds: float = 20,
    almacen: AlmacenFicheros | None = None,
    max_upload_mb: int = 50,
    espera_borrado: float = ESPERA_TURNO_SEGUNDOS,
    confiar_cf_connecting_ip: bool = True,
) -> FastAPI:
    """Construye la app ``/v1``. ``agentes`` son SOLO los que declaran ``channels.gateway``."""
    if not agentes:
        raise ValueError("El canal gateway necesita al menos un agente que declare el canal.")

    app = FastAPI(title="Inaki Gateway", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    # Por defecto comparten ``gateway.db`` con los dispositivos; el canal inyecta los suyos
    # para poder parar el hub y su purga en ``stop()``.
    sesiones = sesiones or SqliteSesiones(store.ruta)
    hub = hub or HubEventos(sesiones, retencion_horas=72)
    servicio = servicio or ServicioSesiones(sesiones, hub)
    almacen = almacen or AlmacenFicheros(SqliteFicheros(store.ruta))
    turnos = turnos or GestorTurnos(
        sesiones=sesiones, hub=hub, agentes=agentes, ficheros=almacen.ficheros
    )
    efimeros = efimeros or GestorEfimeros(
        agentes=agentes, almacen=AlmacenEfimero(), sse_heartbeat_seconds=sse_heartbeat_seconds
    )
    app.state.efimeros = efimeros
    dispositivos = dispositivos or CentralDeDispositivos(hub)
    app.state.dispositivos = dispositivos
    app.state.sesiones = sesiones
    app.state.almacen = almacen
    app.state.ficheros = almacen.ficheros
    app.state.hub = hub
    app.state.turnos = turnos
    autenticador = Autenticador(store, identity_gate)
    limite_global = LimitadorPorIp(rate_limit_per_minute)
    limite_pair = LimitadorPorIp(pair_limit_per_minute)
    fallos_por_ip = LimitadorPorIp(pair_fallidos_por_ip, ventana=3600.0)
    fallos_global = LimitadorPorIp(pair_fallidos_global, ventana=3600.0)
    # ``canjear`` exige un ``agent_id``, y solo lo usa para elegir qué agente entrega el
    # aviso "nueva puerta vinculada" a las otras puertas del usuario. Cualquiera de los
    # que declaran el canal sirve: tomamos el primero por orden para que sea determinista.
    agente_de_aviso = sorted(agentes)[0]

    @app.middleware("http")
    async def _rate_limit(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        ip = ip_del_cliente(request, confiar_cf=confiar_cf_connecting_ip)
        if not limite_global.permitir(ip):
            return _error(
                429,
                "limite_excedido",
                "Demasiadas peticiones: reintentá en unos segundos.",
                **{"Retry-After": str(limite_global.segundos_para_reintentar(ip))},
            )
        if request.url.path == "/v1/pair" and not limite_pair.permitir(ip):
            return _error(
                429,
                "limite_excedido",
                "Demasiados intentos de emparejar: reintentá en unos minutos.",
                **{"Retry-After": str(limite_pair.segundos_para_reintentar(ip))},
            )
        return await call_next(request)

    @app.exception_handler(ErrorApi)
    async def _h_error_api(_: Request, exc: ErrorApi) -> JSONResponse:
        # La forma estable ``{error, detalle}`` más los campos extra del error (``pendientes``).
        return JSONResponse(
            {"error": exc.error, "detalle": exc.detalle, **exc.extra}, status_code=exc.status
        )

    @app.exception_handler(NoAutenticadoError)
    async def _h_no_autenticado(_: Request, exc: NoAutenticadoError) -> JSONResponse:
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
    async def _h_validacion(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Solo campo y motivo: el ``input`` echado podría ser un token.
        campos = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'] if p != 'body')}: {e['msg']}" for e in exc.errors()
        )
        return _error(422, "solicitud_invalida", campos or "El cuerpo de la petición no es válido.")

    @app.exception_handler(Exception)
    async def _h_inesperado(_: Request, exc: Exception) -> JSONResponse:
        # El texto de la excepción no sale: solo su clase, al log del operador.
        logger.error("Error inesperado en el canal gateway: %s", type(exc).__name__, exc_info=exc)
        return _error(500, "error_interno", "Error interno del servidor.")

    async def autenticado(request: Request) -> Autenticado:
        return await autenticador.autenticar(request.headers.get("Authorization"))

    @app.post("/v1/pair")
    async def pair(cuerpo: PairRequest, request: Request) -> dict[str, Any]:
        ip = ip_del_cliente(request, confiar_cf=confiar_cf_connecting_ip)
        # Reservar el fallo ANTES del await (como la identidad): una ráfaga concurrente
        # no supera el tope mientras espera. Si el canje no fue un fallo, se libera.
        marca_ip = fallos_por_ip.reservar(ip)
        marca_global = fallos_global.reservar(_TODOS) if marca_ip is not None else None
        if marca_ip is None or marca_global is None:
            if marca_ip is not None:
                fallos_por_ip.liberar(ip, marca_ip)
            raise ErrorApi(429, "canjes_agotados", "Demasiados intentos fallidos: probá más tarde.")

        def _no_fue_fallo() -> None:
            fallos_por_ip.liberar(ip, marca_ip)
            fallos_global.liberar(_TODOS, marca_global)

        device_id = generar_device_id()
        token_dispositivo = generar_token_dispositivo()
        # La fila se crea ANTES de canjear: si el canje falla se borra, y si el canje
        # sale bien nunca queda un vínculo sin su cerradura.
        await store.crear(device_id, cuerpo.nombre_dispositivo, hash_token(token_dispositivo))
        try:
            usuario = await identity_gate.canjear(
                cuerpo.token_registro,
                CANAL,
                device_id,
                cuerpo.nombre_dispositivo,
                agent_id=agente_de_aviso,
            )
        except TokenInvalidoError:
            await store.borrar(device_id)
            raise ErrorApi(
                401, "token_invalido", "El token de registro no existe, venció o ya se usó."
            ) from None
        except CanjesAgotadosError:
            _no_fue_fallo()  # ya lo contó la identidad
            await store.borrar(device_id)
            raise ErrorApi(
                429, "canjes_agotados", "Demasiados intentos fallidos: probá más tarde."
            ) from None
        except BaseException:
            _no_fue_fallo()  # un fallo del almacén no se le cobra al cliente
            await store.borrar(device_id)
            raise
        _no_fue_fallo()
        logger.info("Dispositivo emparejado: %s (usuario %s)", device_id, usuario.usuario_id)
        return {
            "token_dispositivo": token_dispositivo,
            "device_id": device_id,
            "usuario": _usuario_json(usuario),
            "agentes": _agentes_json(usuario, agentes),
        }

    @app.get("/v1/me")
    async def me(auth: Autenticado = Depends(autenticado)) -> dict[str, Any]:
        return {
            "usuario": _usuario_json(auth.usuario),
            "agentes": _agentes_json(auth.usuario, agentes),
        }

    registrar_rutas_sesiones(
        app,
        autenticado=autenticado,
        identity_gate=identity_gate,
        agentes=agentes,
        servicio=servicio,
        turnos=turnos,
        hub=hub,
        sse_heartbeat_seconds=sse_heartbeat_seconds,
        media=ServicioMedia(agentes=agentes, almacen=almacen, turnos=turnos),
        ficheros=almacen.ficheros,
        max_upload_mb=max_upload_mb,
        borrado=ServicioBorrado(
            sesiones=sesiones,
            ficheros=almacen.ficheros,
            hub=hub,
            turnos=turnos,
            agentes=agentes,
            espera_turno=espera_borrado,
        ),
    )
    registrar_rutas_ficheros(app, autenticado=autenticado, ficheros=almacen.ficheros)
    registrar_rutas_efimeras(
        app, autenticado=autenticado, efimeros=efimeros, max_upload_mb=max_upload_mb
    )
    registrar_rutas_dispositivo(app, autenticado=autenticado, central=dispositivos)
    return app
