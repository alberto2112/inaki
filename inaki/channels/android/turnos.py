"""El turno persistente del canal Android: correrlo en segundo plano y contarlo por SSE.

``POST /v1/sessions/{id}/messages`` responde ``202`` al instante: el turno corre en una
tarea que POSEE el canal (no la petición, que la app puede cortar) y todo lo que ocurre
sale por el hub como eventos. El routing "scope ocupado → persistir y avisar / libre →
ejecutar" es el compartido del kernel (``dispatch_inbound_turn``), igual que en Telegram.

Orden de los eventos de un turno que corre::

    message.created (usuario) · turn.started · [turn.thinking · tool.* · turn.intermediate]*
    · message.created (asistente) · turn.finished          (o ``turn.failed`` en vez del cierre)

Con el scope ocupado: ``message.created`` (usuario) y ``inflight.ack``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timezone

from inaki.channels.android.auth import CANAL
from inaki.channels.android.errores import ErrorApi
from inaki.channels.android.hub import HubEventos
from inaki.channels.android.mensajes import buscar_id_reciente, mensaje_json
from inaki.channels.android.ports import AgenteAlcanzable
from inaki.channels.android.sesiones import Sesion, SqliteSesiones
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.kernel.ports.channel_port import IIntermediateSink
from inaki.kernel.turn_dispatch import dispatch_inbound_turn
from inaki.shared.channel_context import ChannelContext
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.identity import CANAL_USUARIO, IdentityScope
from inaki.shared.message import Message, Role

logger = logging.getLogger(__name__)

ESTADO_INICIADO = "iniciado"
ESTADO_ENCOLADO = "encolado"


def clasificar_error(exc: BaseException) -> str:
    """Clase estable de un fallo de turno: es lo único que sale al cliente (nunca ``str(exc)``)."""
    if isinstance(exc, asyncio.CancelledError):
        return "cancelado"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ToolLoopMaxIterationsError):
        return "max_iterations"
    return "exception"


class SinkSse(IIntermediateSink):
    """Lo que el turno cuenta mientras corre, como eventos transitorios de la sesión.

    El kernel AVISA y el canal decide qué mostrar (``kernel-limpio``): Android muestra los
    intermedios, el razonamiento y las tools. Un fallo al publicar nunca rompe el turno.
    """

    def __init__(self, hub: HubEventos, usuario_id: str, session_id: str) -> None:
        self._hub = hub
        self._usuario_id = usuario_id
        self._session_id = session_id

    async def _publicar(self, tipo: str, extra: dict[str, object] | None = None) -> None:
        try:
            await self._hub.publicar(
                self._usuario_id, tipo, {"session_id": self._session_id, **(extra or {})}
            )
        except Exception:  # noqa: BLE001 — un aviso perdido no vale un turno roto
            logger.warning(
                "Android: no se pudo publicar %s de la sesión %s", tipo, self._session_id
            )

    async def emit(self, text: str) -> None:
        await self._publicar("turn.intermediate", {"text": text})

    async def thinking(self) -> None:
        await self._publicar("turn.thinking")

    async def tool_started(self, name: str) -> None:
        await self._publicar("tool.started", {"name": name})

    async def tool_finished(self, name: str, ok: bool) -> None:
        await self._publicar("tool.finished", {"name": name, "ok": ok})


class GestorTurnos:
    """Dueño de los turnos persistentes en curso: los corre, los cuenta, los cancela y los drena."""

    def __init__(
        self,
        *,
        sesiones: SqliteSesiones,
        hub: HubEventos,
        agentes: Mapping[str, AgenteAlcanzable],
        reloj: Callable[[], datetime] | None = None,
    ) -> None:
        self._sesiones = sesiones
        self._hub = hub
        self._agentes = agentes
        self._reloj = reloj or (lambda: datetime.now(timezone.utc))
        self._tareas: set[asyncio.Task[None]] = set()
        # clave -> ficha del turno que la marcó: solo esa tarea puede desmarcarla.
        self._trabajando: dict[tuple[str, str], object] = {}
        self._cerrado = False

    # --- consultas ----------------------------------------------------------------

    def trabajando(self, agent_id: str, session_id: str) -> bool:
        """``True`` si esta sesión tiene un turno corriendo ahora (los de este canal)."""
        return (agent_id, session_id) in self._trabajando

    # --- entrada ------------------------------------------------------------------

    async def iniciar(self, usuario: UsuarioResuelto, sesion: Sesion, texto: str) -> str:
        """Lanza el turno y devuelve ``iniciado`` o ``encolado`` apenas se sabe cuál.

        El turno sigue en una tarea del canal aunque la petición se corte.
        """
        if self._cerrado:
            raise ErrorApi(
                503, "servidor_reiniciando", "El servidor se está reiniciando: reintentá en breve."
            )
        estado: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        # Recoge la excepción aunque nadie espere ya (petición cortada): sin esto asyncio
        # avisaría "exception was never retrieved".
        estado.add_done_callback(lambda f: f.cancelled() or f.exception())
        tarea = asyncio.create_task(
            self._correr(usuario, sesion, texto, estado), name=f"android-turno-{sesion.session_id}"
        )
        self._tareas.add(tarea)
        tarea.add_done_callback(self._tareas.discard)
        return await asyncio.shield(estado)

    async def cancelar(self, sesion: Sesion) -> bool:
        """Kill-switch cooperativo del turno de la sesión; ``False`` si no había uno."""
        agente = self._agentes[sesion.agent_id]
        return await agente.scope_registry.request_cancel(
            (sesion.agent_id, CANAL, sesion.session_id)
        )

    # --- ciclo de vida ------------------------------------------------------------

    async def esperar(self) -> None:
        """Espera a que no quede ningún turno en curso (sin cancelar nada)."""
        while self._tareas:
            await asyncio.gather(*list(self._tareas), return_exceptions=True)

    async def drenar(self, timeout: float) -> None:
        """Deja de aceptar turnos, espera a los vivos ``timeout`` s y cancela los que queden.

        Contrato de ``IChannel.stop``: la respuesta que el canal le debe al usuario se
        entrega antes de apagar. Lo cancelado se anuncia como ``turn.failed`` ``cancelado``.
        """
        self._cerrado = True
        pendientes = set(self._tareas)
        if not pendientes:
            return
        _, vivas = await asyncio.wait(pendientes, timeout=timeout)
        for tarea in vivas:
            tarea.cancel()
        if vivas:
            await asyncio.gather(*vivas, return_exceptions=True)

    def reabrir(self) -> None:
        self._cerrado = False

    # --- el turno -----------------------------------------------------------------

    @staticmethod
    def _fijar(estado: asyncio.Future[str], valor: str) -> None:
        if not estado.done():
            estado.set_result(valor)

    async def _tocar(self, usuario_id: str, session_id: str) -> None:
        await self._sesiones.tocar(usuario_id, session_id, self._reloj())

    async def _mensaje_usuario(self, usuario_id: str, session_id: str, texto: str) -> None:
        """``message.created`` del mensaje del usuario. Su fila aún no se conoce: el id va ``None``."""
        mensaje = Message(role=Role.USER, content=texto, timestamp=self._reloj())
        await self._hub.publicar(
            usuario_id,
            "message.created",
            {"session_id": session_id, "message": mensaje_json(None, mensaje)},
            True,
        )
        await self._tocar(usuario_id, session_id)

    async def _publicar_fallo(self, usuario_id: str, session_id: str, clase: str) -> None:
        await self._hub.publicar(
            usuario_id, "turn.failed", {"session_id": session_id, "error_clase": clase}, True
        )

    async def _correr(
        self,
        usuario: UsuarioResuelto,
        sesion: Sesion,
        texto: str,
        estado: asyncio.Future[str],
    ) -> None:
        agente = self._agentes[sesion.agent_id]
        agent_id, sid, uid = sesion.agent_id, sesion.session_id, usuario.usuario_id
        clave = (agent_id, sid)
        iniciado = False
        ficha = object()
        clase_fallo: str | None = None

        async def ejecutar() -> str:
            nonlocal iniciado, clase_fallo
            iniciado = True
            self._trabajando[clave] = ficha
            self._fijar(estado, ESTADO_INICIADO)
            await self._mensaje_usuario(uid, sid, texto)
            await self._hub.publicar(uid, "turn.started", {"session_id": sid})
            ctx = ChannelContext(
                channel_type=CANAL,
                user_id=uid,
                chat_id=sid,
                sender_name=usuario.nombre or None,
                # Un recordatorio agendado desde esta sesión vuelve a ella, no a la Bandeja.
                reply_to=f"{uid}/{sid}",
            )
            try:
                return await agente.run_agent.execute(
                    user_input=texto,
                    ctx=ctx,
                    channel=CANAL,
                    chat_id=sid,
                    identidad=IdentityScope(CANAL_USUARIO, uid),
                    es_operador=usuario.rol == Rol.OPERADOR,
                    intermediate_sink=SinkSse(self._hub, uid, sid),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — se clasifica y se cuenta por turn.failed
                clase_fallo = clasificar_error(exc)
                logger.error(
                    "Android: el turno de la sesión %s falló (%s)",
                    sid,
                    type(exc).__name__,
                    exc_info=exc,
                )
                return ""

        try:
            resultado = await dispatch_inbound_turn(
                scope_registry=agente.scope_registry,
                history=agente.history,
                scope=(agent_id, CANAL, sid),
                message=texto,
                execute=ejecutar,
            )
            if not resultado.executed:
                # Scope ocupado: el mensaje ya quedó en history.db para el loop vivo.
                self._fijar(estado, ESTADO_ENCOLADO)
                await self._mensaje_usuario(uid, sid, texto)
                await self._hub.publicar(uid, "inflight.ack", {"session_id": sid})
            elif clase_fallo is not None:
                await self._publicar_fallo(uid, sid, clase_fallo)
            else:
                await self._cerrar_turno(usuario, sesion, resultado.reply)
        except asyncio.CancelledError:
            if iniciado:
                await self._publicar_fallo(uid, sid, "cancelado")
            raise
        except Exception as exc:  # noqa: BLE001 — nunca se pierde el turno en silencio
            logger.error(
                "Android: error inesperado en el turno de la sesión %s (%s)",
                sid,
                type(exc).__name__,
                exc_info=exc,
            )
            if not estado.done():
                estado.set_exception(exc)
            elif iniciado:
                await self._publicar_fallo(uid, sid, clasificar_error(exc))
        finally:
            # Solo la tarea que marcó puede desmarcar: un encolado nunca marcó, y un turno
            # nuevo (scope ya libre) tiene su propia ficha aunque este aún esté cerrando.
            if self._trabajando.get(clave) is ficha:
                del self._trabajando[clave]
            if not estado.done():
                estado.set_exception(
                    ErrorApi(503, "servidor_reiniciando", "El servidor se está reiniciando.")
                )

    async def _cerrar_turno(self, usuario: UsuarioResuelto, sesion: Sesion, respuesta: str) -> None:
        """La respuesta del asistente y el cierre. Va DESPUÉS de liberar el scope: un mensaje
        que la app mande al ver ``turn.finished`` arranca otro turno, no queda encolado en
        uno que ya terminó."""
        uid, sid = usuario.usuario_id, sesion.session_id
        if respuesta.strip():
            agente = self._agentes[sesion.agent_id]
            id_fila = await buscar_id_reciente(
                agente.history_store, sesion.agent_id, sid, Role.ASSISTANT, respuesta
            )
            mensaje = Message(role=Role.ASSISTANT, content=respuesta, timestamp=self._reloj())
            await self._hub.publicar(
                uid,
                "message.created",
                {"session_id": sid, "message": mensaje_json(id_fila, mensaje)},
                True,
            )
            await self._tocar(uid, sid)
        await self._hub.publicar(uid, "turn.finished", {"session_id": sid}, True)
