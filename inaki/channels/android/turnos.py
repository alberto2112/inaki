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
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from inaki.channels.android.auth import CANAL
from inaki.channels.android.errores import ErrorApi
from inaki.channels.android.hub import HubEventos
from inaki.channels.android.mensajes import buscar_id_reciente, mensaje_json
from inaki.channels.android.ports import AgenteAlcanzable, ProcesadorDeFotos
from inaki.channels.android.sesiones import Sesion, SqliteSesiones
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.kernel.ports.channel_port import IIntermediateSink
from inaki.kernel.turn_dispatch import dispatch_inbound_turn
from inaki.shared.attachment import IncomingAttachment, format_analysis_delta, format_attachment
from inaki.shared.channel_context import ChannelContext
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.identity import CANAL_USUARIO, IdentityScope
from inaki.shared.message import Message, Role

logger = logging.getLogger(__name__)

ESTADO_INICIADO = "iniciado"
ESTADO_ENCOLADO = "encolado"
ESTADO_DEPOSITADO = "depositado"
"""El mensaje quedó en el historial SIN turno (un fichero sin instrucción, una voz que no se
transcribió): la app lo ve en la sesión y el próximo turno lo lee en su contexto."""

Adjuntos = Sequence[Mapping[str, Any]]
PrepararMedia = Callable[[bool], Awaitable[bool]]
"""Trabajo previo al turno de un mensaje con media, ya con el slot del scope resuelto.

Recibe ``slot_tomado`` y devuelve ``True`` si hay que correr el turno (derivado del historial).
Persiste el mensaje y lo anuncia; con el slot ocupado por otro turno solo lo deja para que
ese turno lo drene."""


def clasificar_error(exc: BaseException) -> str:
    """Clase estable de un fallo de turno: es lo único que sale al cliente (nunca ``str(exc)``)."""
    if isinstance(exc, asyncio.CancelledError):
        return "cancelado"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ToolLoopMaxIterationsError):
        return "max_iterations"
    return "exception"


class _FalloDeMedia(Exception):
    """El trabajo previo de un mensaje con media falló: ``clase`` es lo que se cuenta."""

    def __init__(self, clase: str) -> None:
        super().__init__(clase)
        self.clase = clase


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

    async def iniciar(
        self,
        usuario: UsuarioResuelto,
        sesion: Sesion,
        texto: str,
        adjuntos: Adjuntos | None = None,
    ) -> str:
        """Lanza el turno y devuelve ``iniciado`` o ``encolado`` apenas se sabe cuál.

        El turno sigue en una tarea del canal aunque la petición se corte. ``adjuntos`` son
        los ficheros que ya van referenciados dentro de ``texto`` (solo para anunciarlos).
        """
        return await self._lanzar(
            sesion,
            lambda estado: self._correr(usuario, sesion, texto, estado, adjuntos),
        )

    async def iniciar_foto(
        self,
        usuario: UsuarioResuelto,
        sesion: Sesion,
        *,
        att: IncomingAttachment,
        caption: str,
        imagen: bytes,
        procesar: ProcesadorDeFotos,
        adjuntos: Adjuntos | None = None,
    ) -> str:
        """Una foto con análisis: el slot se toma ANTES del trabajo pesado (como Telegram).

        El bloque ``@photo`` se persiste primero (da el ``history_id`` que el análisis
        necesita); con el slot propio el análisis ENRIQUECE esa misma fila y corre un turno
        derivado del historial; con el scope ocupado va como fila nueva que referencia la
        foto (``format_analysis_delta``) —el turno vivo la drena— y se avisa ``inflight.ack``.
        ``dispatch_inbound_turn`` no sirve acá: decide el camino al final, con el trabajo hecho.
        """
        agente = self._agentes[sesion.agent_id]
        uid, sid = usuario.usuario_id, sesion.session_id

        async def preparar(slot: bool) -> bool:
            contenido = format_attachment(att, caption=caption)
            history_id = await agente.history.record_photo_message(
                contenido, channel=CANAL, chat_id=sid
            )
            await self._mensaje_usuario(uid, sid, contenido, history_id or None, adjuntos)
            if slot:
                await self._hub.publicar(uid, "turn.started", {"session_id": sid})
            try:
                resultado = await procesar.execute(
                    image_bytes=imagen,
                    history_id=history_id,
                    agent_id=sesion.agent_id,
                    channel=CANAL,
                    chat_id=sid,
                    chat_type="private",
                    analysis_only=bool(caption),
                )
            except Exception as exc:  # noqa: BLE001 — el análisis fallido no tumba el canal
                logger.error(
                    "Android: el análisis de la foto de la sesión %s falló (%s)",
                    sid,
                    type(exc).__name__,
                    exc_info=exc,
                )
                if slot:
                    raise _FalloDeMedia(clasificar_error(exc)) from None
                return False
            if resultado.should_skip_run_agent:
                return False  # visión apagada: el bloque ya quedó; no hay turno
            if not slot:
                if resultado.text_context:
                    await agente.history.record_user_message(
                        format_analysis_delta(att, resultado.text_context),
                        channel=CANAL,
                        chat_id=sid,
                    )
                await self._hub.publicar(uid, "inflight.ack", {"session_id": sid})
                return False
            await agente.history.update_message_content(
                history_id,
                format_attachment(att, analysis=resultado.text_context, caption=caption),
            )
            return True

        return await self._lanzar(
            sesion, lambda estado: self._correr_media(usuario, sesion, preparar, estado)
        )

    async def iniciar_album(
        self,
        usuario: UsuarioResuelto,
        sesion: Sesion,
        bloque: str,
        adjuntos: Adjuntos | None = None,
    ) -> str:
        """Un álbum (varios adjuntos de un POST): un bloque ``@album`` y un turno derivado.

        Como Telegram, no se analiza. Con el scope ocupado solo se persiste: el turno vivo
        lo drena entre iteraciones.
        """
        agente = self._agentes[sesion.agent_id]
        uid, sid = usuario.usuario_id, sesion.session_id

        async def preparar(slot: bool) -> bool:
            await agente.history.record_user_message(bloque, channel=CANAL, chat_id=sid)
            id_fila = await buscar_id_reciente(
                agente.history_store, sesion.agent_id, sid, Role.USER, bloque
            )
            await self._mensaje_usuario(uid, sid, bloque, id_fila, adjuntos)
            if slot:
                await self._hub.publicar(uid, "turn.started", {"session_id": sid})
                return True
            await self._hub.publicar(uid, "inflight.ack", {"session_id": sid})
            return False

        return await self._lanzar(
            sesion, lambda estado: self._correr_media(usuario, sesion, preparar, estado)
        )

    async def depositar(
        self,
        usuario: UsuarioResuelto,
        sesion: Sesion,
        bloque: str,
        adjuntos: Adjuntos | None = None,
    ) -> str:
        """Deja ``bloque`` en el historial SIN turno (persistencia simétrica de la media).

        Un fichero sin instrucción o una voz que no se pudo transcribir dejan rastro: el
        agente se entera de que llegó, y el próximo turno del usuario lo ve en su contexto.
        """
        if self._cerrado:
            raise ErrorApi(
                503, "servidor_reiniciando", "El servidor se está reiniciando: reintentá en breve."
            )
        agente = self._agentes[sesion.agent_id]
        sid = sesion.session_id
        await agente.history.record_user_message(bloque, channel=CANAL, chat_id=sid)
        id_fila = await buscar_id_reciente(
            agente.history_store, sesion.agent_id, sid, Role.USER, bloque
        )
        await self._mensaje_usuario(usuario.usuario_id, sid, bloque, id_fila, adjuntos)
        return ESTADO_DEPOSITADO

    async def _lanzar(
        self, sesion: Sesion, correr: Callable[[asyncio.Future[str]], Coroutine[Any, Any, None]]
    ) -> str:
        """Lanza ``correr(estado)`` como tarea del canal y espera el estado inicial."""
        if self._cerrado:
            raise ErrorApi(
                503, "servidor_reiniciando", "El servidor se está reiniciando: reintentá en breve."
            )
        estado: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        # Recoge la excepción aunque nadie espere ya (petición cortada): sin esto asyncio
        # avisaría "exception was never retrieved".
        estado.add_done_callback(lambda f: f.cancelled() or f.exception())
        tarea = asyncio.create_task(correr(estado), name=f"android-turno-{sesion.session_id}")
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

    async def _mensaje_usuario(
        self,
        usuario_id: str,
        session_id: str,
        texto: str,
        id_fila: int | None = None,
        adjuntos: Adjuntos | None = None,
    ) -> None:
        """``message.created`` del mensaje del usuario.

        En un turno de texto su fila aún no se conoce (el id va ``None``); la media la
        persiste el canal antes de anunciarla y pasa el suyo.
        """
        mensaje = Message(role=Role.USER, content=texto, timestamp=self._reloj())
        await self._hub.publicar(
            usuario_id,
            "message.created",
            {"session_id": session_id, "message": mensaje_json(id_fila, mensaje, adjuntos)},
            True,
        )
        await self._tocar(usuario_id, session_id)

    async def _publicar_fallo(self, usuario_id: str, session_id: str, clase: str) -> None:
        await self._hub.publicar(
            usuario_id, "turn.failed", {"session_id": session_id, "error_clase": clase}, True
        )

    async def _ejecutar_turno(
        self, usuario: UsuarioResuelto, sesion: Sesion, user_input: str | None
    ) -> tuple[str, str | None]:
        """Corre el agente y devuelve ``(respuesta, clase_fallo)``.

        ``user_input=None`` es el turno derivado del historial (la media ya persistida). Un
        fallo se clasifica y se loguea por su clase: nunca ``str(exc)``. La cancelación
        propaga.
        """
        agente = self._agentes[sesion.agent_id]
        uid, sid = usuario.usuario_id, sesion.session_id
        ctx = ChannelContext(
            channel_type=CANAL,
            user_id=uid,
            chat_id=sid,
            sender_name=usuario.nombre or None,
            # Un recordatorio agendado desde esta sesión vuelve a ella, no a la Bandeja.
            reply_to=f"{uid}/{sid}",
        )
        try:
            respuesta = await agente.run_agent.execute(
                user_input=user_input,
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
            logger.error(
                "Android: el turno de la sesión %s falló (%s)",
                sid,
                type(exc).__name__,
                exc_info=exc,
            )
            return "", clasificar_error(exc)
        return respuesta, None

    async def _correr(
        self,
        usuario: UsuarioResuelto,
        sesion: Sesion,
        texto: str,
        estado: asyncio.Future[str],
        adjuntos: Adjuntos | None = None,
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
            await self._mensaje_usuario(uid, sid, texto, None, adjuntos)
            await self._hub.publicar(uid, "turn.started", {"session_id": sid})
            respuesta, clase_fallo = await self._ejecutar_turno(usuario, sesion, texto)
            return respuesta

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
                await self._mensaje_usuario(uid, sid, texto, None, adjuntos)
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

    async def _correr_media(
        self,
        usuario: UsuarioResuelto,
        sesion: Sesion,
        preparar: PrepararMedia,
        estado: asyncio.Future[str],
    ) -> None:
        """El turno de un mensaje con media: el slot se toma ANTES de preparar (foto, álbum).

        Mismos eventos, misma ficha de ``trabajando`` y misma clasificación de fallos que
        ``_correr``; cambia el orden: ``preparar`` (persistir, analizar) corre con el slot ya
        resuelto y decide si hay turno, que entonces se deriva del historial.
        """
        agente = self._agentes[sesion.agent_id]
        agent_id, sid, uid = sesion.agent_id, sesion.session_id, usuario.usuario_id
        scope = (agent_id, CANAL, sid)
        clave = (agent_id, sid)
        ficha = object()
        slot = False
        clase_fallo: str | None = None
        respuesta = ""
        try:
            slot = await agente.scope_registry.try_mark_busy(scope)
            if slot:
                self._trabajando[clave] = ficha
                self._fijar(estado, ESTADO_INICIADO)
            else:
                self._fijar(estado, ESTADO_ENCOLADO)
            try:
                try:
                    correr = await preparar(slot)
                except _FalloDeMedia as fallo:
                    correr, clase_fallo = False, fallo.clase
                if slot and correr:
                    respuesta, clase_fallo = await self._ejecutar_turno(usuario, sesion, None)
            finally:
                # Antes de cerrar: un mensaje que la app mande al ver ``turn.finished``
                # arranca otro turno, no queda encolado en uno que ya terminó.
                if slot:
                    await agente.scope_registry.mark_idle(scope)
            if slot:
                if clase_fallo is not None:
                    await self._publicar_fallo(uid, sid, clase_fallo)
                else:
                    await self._cerrar_turno(usuario, sesion, respuesta)
        except asyncio.CancelledError:
            if slot:
                await self._publicar_fallo(uid, sid, "cancelado")
            raise
        except Exception as exc:  # noqa: BLE001 — nunca se pierde el turno en silencio
            logger.error(
                "Android: error inesperado en el turno de media de la sesión %s (%s)",
                sid,
                type(exc).__name__,
                exc_info=exc,
            )
            if not estado.done():
                estado.set_exception(exc)
            elif slot:
                await self._publicar_fallo(uid, sid, clasificar_error(exc))
        finally:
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
