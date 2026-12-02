"""El turno efímero del canal Android: el contexto vive en el dispositivo.

``POST /v1/ephemeral/turn`` trae el historial en cada turno, lo ejecuta con
``execute_inyectado`` (nunca toca ``history.db``) y lo cuenta por el stream de la PROPIA
petición: ``turn.started · [turn.thinking · tool.* · turn.intermediate]* · final`` (o
``turn.failed``), sin ``id:`` porque nada es durable ni pasa por el hub. El servidor no
guarda nada del turno: ni el historial, ni la respuesta, ni logs con contenido.

Lo que el usuario manda con el turno en vuelo se incorpora (lo drena el kernel en sus
checkpoints) y, si llega después del último, se une con ``\\n`` y corre OTRO turno en el
mismo stream antes del ``final`` (hasta ``MAX_ENCADENADOS``); el resto vuelve en el
``final`` como ``no_incorporados`` (cadena). Si el turno falla o se cancela, lo encolado
vuelve igual en el ``turn.failed``: un mensaje con ``inflight.ack`` nunca se pierde.

Si el ``historial`` entrante está vacío (el primer turno) el ``final`` suma ``titulo``: lo
calcula el LLM del agente y el servidor no lo guarda (``titulos.generar_titulo``).

El turno corre en una tarea que POSEE el gestor (como los persistentes): ``stop()`` la
cancela y la cuenta, y una petición cortada la cancela (nadie recibiría la respuesta).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from inaki.channels.android.adjuntos_efimeros import EPH_ID, AlmacenEfimero, Guardado
from inaki.channels.android.auth import CANAL
from inaki.channels.android.errores import ErrorApi
from inaki.channels.android.ficheros import tipo_de_adjunto
from inaki.channels.android.titulos import generar_titulo
from inaki.channels.android.hub import formatear_evento
from inaki.channels.android.mensajes import mensaje_json, reescribir_rutas
from inaki.channels.android.ports import AgenteAlcanzable
from inaki.channels.android.subidas import Subida
from inaki.channels.android.turnos import clasificar_error
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.kernel.domain.inflight import ColaInflight
from inaki.kernel.ports.channel_port import IIntermediateSink
from inaki.kernel.ports.turn_tracer_port import ITurnTracer, NullTurnTracer
from inaki.shared.attachment import IncomingAttachment, format_album, format_attachment
from inaki.shared.channel_context import ChannelContext
from inaki.shared.errors import TranscriptionError, TranscriptionFileTooLargeError
from inaki.shared.identity import CANAL_USUARIO, IdentityScope
from inaki.shared.message import Message, Role

logger = logging.getLogger(__name__)

HISTORIAL_MAX_MENSAJES = 500
"""Mensajes máximos del historial que manda el cliente (rastro protocolar incluido). Pasado
el tope es 422: el servidor no recorta en silencio lo que el cliente cree haber mandado."""
HISTORIAL_MAX_BYTES = 2 * 1024 * 1024
"""Bytes máximos del JSON ``datos`` (historial, estado y texto)."""
TEXTO_MAXIMO = 20_000
"""Caracteres máximos del texto del turno (el mismo tope que un mensaje persistente)."""

ROLES_DEL_CLIENTE = frozenset({Role.USER, Role.ASSISTANT, Role.TOOL, Role.TOOL_RESULT})
"""Roles que puede traer un historial del cliente. ``system`` NO: el prompt del sistema lo
arma el servidor, y un ``system`` fabricado no tiene por qué obedecerse."""
_PROHIBIDOS_EN_MENSAJE = ("thinking", "provider_content")
"""Campos que el servidor nunca entrega (no se persisten, ver ``Message``): si el cliente los
manda es un cliente roto o uno que fabrica historial; se rechaza con el motivo."""

MAX_ENCADENADOS = 3
"""Turnos extra que se encadenan con lo que llegó tras el último checkpoint. Pasado el tope,
el resto vuelve al cliente (``no_incorporados``): un cliente que no calla no ata el turno."""

MIME_VOZ_POR_DEFECTO = "audio/ogg"

_CONTEXTO_PERMITIDO = frozenset({"agent_id", "turn_id", "channel", "chat_id"})
_CAMPOS_PERMITIDOS = frozenset(
    {
        "ephemeral",
        "skip_marker",
        "es_operador",
        "skip_persist",
        "bypass",
        "tools",
        "skills",
        "knowledge_chunks",
        "iteration",
        "tool",
        "call_id",
        "success",
        "tool_calls",
        "thinking",
    }
)
"""Lo ÚNICO que el tracer efímero deja pasar: metadatos sin texto del usuario (nombres de
tool, contadores, banderas). Es una lista de permitidos y no de prohibidos: un campo
nuevo del kernel que lleve contenido no se cuela por llamarse distinto (RF-E10)."""
_LARGO_MAXIMO_VALOR = 64
_DESCARTAR = object()


def _valor_limpio(valor: object) -> object:
    """El valor si es un escalar corto o una lista de cadenas cortas; si no, ``_DESCARTAR``."""
    if valor is None or isinstance(valor, (bool, int, float)):
        return valor
    if isinstance(valor, str):
        return valor if len(valor) <= _LARGO_MAXIMO_VALOR else _DESCARTAR
    if isinstance(valor, (list, tuple)) and all(
        isinstance(v, str) and len(v) <= _LARGO_MAXIMO_VALOR for v in valor
    ):
        return list(valor)
    return _DESCARTAR


def _filtrar(permitidos: frozenset[str], campos: Mapping[str, object]) -> dict[str, object]:
    salida: dict[str, object] = {}
    for clave, valor in campos.items():
        if clave not in permitidos:
            continue
        limpio = _valor_limpio(valor)
        if limpio is not _DESCARTAR:
            salida[clave] = limpio
    return salida


class TracerSinContenido(ITurnTracer):
    """Reenvía al tracer base solo metadatos: nunca el texto del usuario ni del modelo.

    Un turno efímero promete que su contenido no deja huella en el servidor, y el modo
    debug del daemon escribe trazas a disco: este envoltorio las deja sin contenido.
    """

    def __init__(self, base: ITurnTracer | None = None) -> None:
        self._base = base or NullTurnTracer()

    def bind(self, **context: object) -> ITurnTracer:
        return TracerSinContenido(self._base.bind(**_filtrar(_CONTEXTO_PERMITIDO, context)))

    def trace(self, event: str, **fields: object) -> None:
        self._base.trace(event, **_filtrar(_CAMPOS_PERMITIDOS, fields))


def _invalida(detalle: str) -> ErrorApi:
    return ErrorApi(422, "solicitud_invalida", detalle)


def _historial_grande(detalle: str) -> ErrorApi:
    return ErrorApi(422, "historial_demasiado_grande", detalle)


class _MensajeEntrante(BaseModel):
    """Un mensaje del historial del cliente: lo que ``mensaje_json`` le dio (``id`` y
    ``adjuntos`` se ignoran: son de la app)."""

    model_config = ConfigDict(extra="ignore")

    role: Role
    content: str
    timestamp: datetime | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


def validar_historial(bruto: object, tamano_datos: int) -> list[Message]:
    """El historial del cliente como ``Message``; 422 con el motivo si no es válido.

    Raises:
        ErrorApi: 422 ``historial_demasiado_grande`` (cantidad o tamaño) o
            ``solicitud_invalida`` (forma, rol, campos que el servidor nunca entrega).
    """
    if bruto is None:
        return []
    if not isinstance(bruto, list):
        raise _invalida("historial: debe ser una lista")
    if len(bruto) > HISTORIAL_MAX_MENSAJES:
        raise _historial_grande(f"historial: máximo {HISTORIAL_MAX_MENSAJES} mensajes")
    if tamano_datos > HISTORIAL_MAX_BYTES:
        raise _historial_grande(
            f"historial: máximo {HISTORIAL_MAX_BYTES // (1024 * 1024)} MB en total"
        )
    mensajes: list[Message] = []
    for i, crudo in enumerate(bruto):
        if not isinstance(crudo, dict):
            raise _invalida(f"historial[{i}]: debe ser un objeto")
        for campo in _PROHIBIDOS_EN_MENSAJE:
            if campo in crudo:
                raise _invalida(f"historial[{i}]: el campo {campo} no se admite")
        try:
            entrante = _MensajeEntrante.model_validate(crudo)
        except ValidationError as exc:
            # Solo campo y motivo: el ``input`` echado es contenido del usuario.
            motivo = "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
            )
            raise _invalida(f"historial[{i}]: {motivo}") from None
        if entrante.role not in ROLES_DEL_CLIENTE:
            raise _invalida(f"historial[{i}]: el rol {entrante.role.value} no se admite")
        for j, llamada in enumerate(entrante.tool_calls or []):
            if "id" in llamada and not isinstance(llamada["id"], str):
                raise _invalida(f"historial[{i}]: tool_calls[{j}].id debe ser una cadena")
        mensajes.append(Message(**entrante.model_dump()))
    return mensajes


def validar_estado(bruto: object) -> ConversationState | None:
    """El sticky state que devolvió el turno anterior (``None`` = sin estado)."""
    if bruto is None:
        return None
    if not isinstance(bruto, dict) or set(bruto) - {"sticky_skills", "sticky_tools"}:
        raise _invalida("estado: solo admite sticky_skills y sticky_tools")
    partes: dict[str, dict[str, int]] = {}
    for campo in ("sticky_skills", "sticky_tools"):
        valor = bruto.get(campo) or {}
        if not isinstance(valor, dict) or not all(
            isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 1000
            for k, v in valor.items()
        ):
            raise _invalida(f"estado.{campo}: debe ser un mapa nombre → turnos restantes")
        partes[campo] = dict(valor)
    return ConversationState(**partes)


def estado_json(estado: ConversationState) -> dict[str, dict[str, int]]:
    return {"sticky_skills": dict(estado.sticky_skills), "sticky_tools": dict(estado.sticky_tools)}


def validar_eph_id(valor: object) -> str:
    if not isinstance(valor, str) or not EPH_ID.match(valor):
        raise _invalida("eph_id: debe ser un identificador de 8 a 64 caracteres [A-Za-z0-9_-]")
    return valor


def _sin_referencias() -> Mapping[str, str]:
    return {}


@dataclass
class _Turno:
    """Un turno efímero en curso: su cola in-flight, su cola de salida y su tarea."""

    clave: tuple[str, str, str]
    cola: ColaInflight = field(default_factory=ColaInflight)
    salida: asyncio.Queue[str | None] = field(default_factory=asyncio.Queue)
    tarea: asyncio.Task[None] | None = None
    referencias: Callable[[], Mapping[str, str]] = field(default=_sin_referencias)
    """``ruta → file:<id>`` de los adjuntos del chat: el borde hacia la app (``reescribir``)."""

    def reescribir(self, texto: str) -> str:
        return reescribir_rutas(texto, self.referencias())

    def emitir(self, tipo: str, payload: dict[str, Any]) -> None:
        self.salida.put_nowait(formatear_evento(tipo, payload, None))

    def cerrar(self) -> None:
        self.salida.put_nowait(None)


class SinkEfimero(IIntermediateSink):
    """Lo que el turno cuenta mientras corre, directo al stream de su petición."""

    def __init__(self, turno: _Turno, eph_id: str) -> None:
        self._turno = turno
        self._eph_id = eph_id

    def _emitir(self, tipo: str, extra: dict[str, Any] | None = None) -> None:
        self._turno.emitir(tipo, {"eph_id": self._eph_id, **(extra or {})})

    async def emit(self, text: str) -> None:
        self._emitir("turn.intermediate", {"text": self._turno.reescribir(text)})

    async def thinking(self) -> None:
        self._emitir("turn.thinking")

    async def tool_started(self, name: str) -> None:
        self._emitir("tool.started", {"name": name})

    async def tool_finished(self, name: str, ok: bool) -> None:
        self._emitir("tool.finished", {"name": name, "ok": ok})


def _adjunto(ruta: str, nombre: str, mime: str, tipo: str | None = None) -> IncomingAttachment:
    return IncomingAttachment(
        type=tipo or tipo_de_adjunto(mime),  # type: ignore[arg-type]
        path=ruta,
        name=nombre,
        mime=mime,
        file_ref=ruta.rsplit("/", 1)[-1],
    )


class GestorEfimeros:
    """Dueño de los turnos efímeros en curso: los corre, encola lo que llega en vuelo y los drena."""

    def __init__(
        self,
        *,
        agentes: Mapping[str, AgenteAlcanzable],
        almacen: AlmacenEfimero,
        sse_heartbeat_seconds: float = 20,
    ) -> None:
        self._agentes = agentes
        self.almacen = almacen
        self._heartbeat = sse_heartbeat_seconds
        # (usuario, agente, eph_id) -> turno. El usuario va en la clave: el mismo eph_id de
        # otro usuario es OTRO turno, nunca un mensaje colado en el de alguien.
        self._activos: dict[tuple[str, str, str], _Turno] = {}
        self._tareas: set[asyncio.Task[None]] = set()
        self._cerrado = False

    # --- consultas / ciclo de vida ------------------------------------------------

    def corriendo(self, usuario_id: str, agent_id: str, eph_id: str) -> bool:
        return (usuario_id, agent_id, eph_id) in self._activos

    def workspaces(self) -> list[str]:
        return [a.agent_config.workspace.path for a in self._agentes.values()]

    async def esperar(self) -> None:
        while self._tareas:
            await asyncio.gather(*list(self._tareas), return_exceptions=True)

    async def drenar(self, timeout: float) -> None:
        """Deja de aceptar turnos, espera a los vivos ``timeout`` s y cancela los que queden.

        Lo cancelado se cuenta por su stream como ``turn.failed`` ``cancelado``. Idempotente.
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
        await asyncio.sleep(0)  # deja que los streams lean el cierre antes de apagar el servidor

    def reabrir(self) -> None:
        self._cerrado = False

    # --- entrada ------------------------------------------------------------------

    def _agente(self, usuario: UsuarioResuelto, agent_id: str) -> AgenteAlcanzable:
        agente = self._agentes.get(agent_id)
        if agente is None or not usuario.permite(agent_id):
            raise ErrorApi(404, "agente_no_disponible", "El agente no está disponible.")
        return agente

    async def texto_del_usuario(
        self,
        usuario: UsuarioResuelto,
        agente: AgenteAlcanzable,
        eph_id: str,
        texto: str | None,
        ficheros: Sequence[Subida],
        voz: Subida | None,
        guardados: list[Guardado] | None = None,
    ) -> str:
        """El texto del turno: el escrito, o el bloque de la gramática de adjuntos.

        Los ficheros van a la carpeta temporal del ``eph_id``. Una foto va como bloque plano:
        ``process_photo`` escribe en stores persistentes (rostros, ids de historial) y un
        turno efímero no puede dejar eso; el modelo ve la ruta y la usa con sus tools.

        Si la petición falla a mitad (voz que no se transcribe, un fichero que no se guarda),
        lo que ELLA guardó se borra antes de propagar el error. ``guardados`` recibe lo que
        quedó en disco, para que el llamador pueda deshacerlo si falla después.
        """
        propios: list[Guardado] = guardados if guardados is not None else []
        try:
            return await self._texto(usuario, agente, eph_id, texto, ficheros, voz, propios)
        except BaseException:
            self.almacen.descartar(propios)
            propios.clear()
            raise

    async def _texto(
        self,
        usuario: UsuarioResuelto,
        agente: AgenteAlcanzable,
        eph_id: str,
        texto: str | None,
        ficheros: Sequence[Subida],
        voz: Subida | None,
        propios: list[Guardado],
    ) -> str:
        workspace = agente.agent_config.workspace.path
        uid = usuario.usuario_id

        async def guardar(subida: Subida) -> tuple[str, str, str]:
            g = await self.almacen.guardar(
                workspace=workspace,
                usuario_id=uid,
                eph_id=eph_id,
                nombre=subida.nombre,
                mime=subida.mime,
                datos=subida.datos,
            )
            propios.append(g)
            return str(g.ruta), g.nombre, g.mime

        if voz is not None:
            transcribir = agente.transcribe_audio
            if transcribir is None:
                raise _invalida_voz("voz_deshabilitada", "Este agente no acepta notas de voz.")
            ruta, nombre, mime = await guardar(
                Subida(voz.nombre, voz.mime or MIME_VOZ_POR_DEFECTO, voz.datos)
            )
            att = _adjunto(ruta, nombre, mime, "audio")
            try:
                transcribir.check_size(len(voz.datos))
                transcripcion = await transcribir.execute(
                    voz.datos, mime, declared_size=len(voz.datos)
                )
            except TranscriptionFileTooLargeError:
                raise _invalida_voz(
                    "audio_demasiado_grande", "El audio es demasiado grande."
                ) from None
            except TranscriptionError as exc:
                logger.warning(
                    "Android: transcripción efímera fallida para '%s' (%s)",
                    agente.agent_config.id,
                    type(exc).__name__,
                )
                raise _invalida_voz(
                    "transcripcion_fallida", "No se pudo transcribir la nota de voz."
                ) from None
            return format_attachment(att, transcription=transcripcion, caption=texto or "")

        if not ficheros:
            assert texto is not None  # el llamador exige texto, ficheros o voz
            return texto
        atts = []
        for subida in ficheros:
            ruta, nombre, mime = await guardar(subida)
            atts.append(_adjunto(ruta, nombre, mime))
        if len(atts) > 1:
            return format_album(atts, caption=texto or "")
        return format_attachment(atts[0], caption=texto or "")

    async def iniciar(
        self,
        usuario: UsuarioResuelto,
        agent_id: str,
        eph_id: str,
        *,
        historial: Any,
        estado: Any,
        tamano_datos: int,
        texto: str | None,
        ficheros: Sequence[Subida] = (),
        voz: Subida | None = None,
    ) -> AsyncGenerator[str, None]:
        """Valida, y devuelve el stream SSE del turno (o el ``inflight.ack`` si ya hay uno).

        La validación y la preparación de adjuntos ocurren ANTES de devolver el stream: un
        error es un 4xx normal, no un evento dentro de un 200.
        """
        if self._cerrado:
            raise ErrorApi(
                503, "servidor_reiniciando", "El servidor se está reiniciando: reintentá en breve."
            )
        agente = self._agente(usuario, agent_id)
        clave = (usuario.usuario_id, agent_id, eph_id)
        if texto is None and not ficheros and voz is None:
            raise _invalida("texto: el mensaje necesita texto, un fichero o una nota de voz")

        # Con un turno vivo, el historial y el estado del POST no se usan: no se validan.
        mensajes: list[Message] | None = None
        estado_cliente: ConversationState | None = None
        if clave not in self._activos:
            mensajes = validar_historial(historial, tamano_datos)
            estado_cliente = validar_estado(estado)
        guardados: list[Guardado] = []
        user_input = await self.texto_del_usuario(
            usuario, agente, eph_id, texto, ficheros, voz, guardados
        )

        vivo = self._activos.get(clave)  # pudo cambiar mientras se guardaban los adjuntos
        if vivo is not None:
            vivo.cola.encolar(Message(role=Role.USER, content=user_input))
            return self._ack(eph_id)
        if mensajes is None:  # el turno vivo terminó mientras tanto: este arranca uno nuevo
            try:
                mensajes = validar_historial(historial, tamano_datos)
                estado_cliente = validar_estado(estado)
            except ErrorApi:
                self.almacen.descartar(guardados)
                raise

        turno = _Turno(clave)
        self._activos[clave] = turno
        tarea = asyncio.create_task(
            self._correr(turno, usuario, agente, eph_id, mensajes, estado_cliente, user_input),
            name=f"android-efimero-{eph_id}",
        )
        turno.tarea = tarea
        self._tareas.add(tarea)
        tarea.add_done_callback(self._tareas.discard)
        return self._flujo(turno)

    # --- el stream ----------------------------------------------------------------

    @staticmethod
    async def _ack(eph_id: str) -> AsyncGenerator[str, None]:
        yield formatear_evento("inflight.ack", {"eph_id": eph_id}, None)

    async def _flujo(self, turno: _Turno) -> AsyncGenerator[str, None]:
        """Los eventos del turno, con un ``: ping`` cada ``heartbeat`` s de silencio."""
        terminado = False
        lectura: asyncio.Future[str | None] | None = None
        try:
            while True:
                if lectura is None:
                    lectura = asyncio.ensure_future(turno.salida.get())
                hecho, _ = await asyncio.wait({lectura}, timeout=self._heartbeat)
                if not hecho:
                    yield ": ping\n\n"
                    continue
                item = lectura.result()
                lectura = None
                if item is None:
                    terminado = True
                    return
                yield item
        finally:
            if lectura is not None:
                lectura.cancel()
            # La petición se cortó antes del cierre: nadie recibiría la respuesta.
            if not terminado and turno.tarea is not None and not turno.tarea.done():
                turno.tarea.cancel()

    # --- el turno -----------------------------------------------------------------

    async def _correr(
        self,
        turno: _Turno,
        usuario: UsuarioResuelto,
        agente: AgenteAlcanzable,
        eph_id: str,
        historial: list[Message],
        estado: ConversationState | None,
        user_input: str,
    ) -> None:
        """Corre el turno y los encadenados, y cuenta el final (o el fallo) por el stream.

        El ``final`` lleva la respuesta del último turno, TODOS los ``mensajes_nuevos`` en
        orden y el último ``estado``; ``no_incorporados`` (cadena) solo si pasado el tope de
        encadenados aún quedaba texto en la cola.
        """
        uid = usuario.usuario_id
        chat_id = f"eph:{eph_id}"
        workspace = agente.agent_config.workspace.path
        turno.referencias = lambda: self.almacen.referencias(workspace, eph_id)
        base = getattr(agente, "tracer", None)
        tracer = TracerSinContenido(base if isinstance(base, ITurnTracer) else None)
        nuevos: list[Message] = []
        estado_actual = estado
        entrada = user_input
        encadenados = 0
        try:
            while True:
                turno.emitir("turn.started", {"eph_id": eph_id})
                resultado = await agente.run_agent.execute_inyectado(
                    historial=[*historial, *nuevos],
                    estado=estado_actual,
                    user_input=entrada,
                    ctx=ChannelContext(channel_type=CANAL, user_id=uid, chat_id=chat_id),
                    channel=CANAL,
                    chat_id=chat_id,
                    identidad=IdentityScope(CANAL_USUARIO, uid),
                    intermediate_sink=SinkEfimero(turno, eph_id),
                    es_operador=usuario.rol == Rol.OPERADOR,
                    inflight=turno.cola,
                    tracer=tracer,
                )
                nuevos.extend(resultado.mensajes_nuevos)
                estado_actual = resultado.estado
                # Sin ``await`` entre vaciar la cola y soltar la clave (o encadenar): un
                # mensaje que llegue después arranca otro turno, y lo que llegó tarde para el
                # último checkpoint corre en el turno siguiente en vez de perderse tras un ack.
                tardios = await turno.cola.pendientes()
                if tardios and encadenados < MAX_ENCADENADOS:
                    encadenados += 1
                    entrada = "\n".join(m.content for m in tardios)
                    continue
                self._soltar(turno)
                break
            payload: dict[str, Any] = {
                "respuesta": turno.reescribir(resultado.respuesta),
                "mensajes_nuevos": [
                    mensaje_json(None, m, None, turno.referencias()) for m in nuevos
                ],
                "estado": estado_json(resultado.estado),
            }
            if tardios:
                payload["no_incorporados"] = turno.reescribir("\n".join(m.content for m in tardios))
            if not historial and resultado.respuesta.strip():
                # El primer turno de la conversación: el título viaja en el ``final`` y el
                # servidor no lo guarda (ni lo loguea). Sin título si el LLM falla.
                titulo = await generar_titulo(
                    getattr(agente, "llm", None), user_input, resultado.respuesta
                )
                if titulo:
                    payload["titulo"] = turno.reescribir(titulo)
            turno.emitir("final", payload)
        except asyncio.CancelledError:
            await self._fallo(turno, "cancelado")
            raise
        except Exception as exc:  # noqa: BLE001 — se clasifica y se cuenta por turn.failed
            # Solo la clase: el texto de la excepción puede traer contenido (de un provider).
            logger.error("Android: el turno efímero %s falló (%s)", eph_id, type(exc).__name__)
            logger.debug("Android: traza del turno efímero %s", eph_id, exc_info=exc)
            await self._fallo(turno, clasificar_error(exc))
        finally:
            self._soltar(turno)
            turno.cerrar()

    async def _fallo(self, turno: _Turno, error_clase: str) -> None:
        """Cuenta el fallo; lo encolado (con ``inflight.ack``) vuelve en ``no_incorporados``.

        Vaciar la cola y soltar la clave van sin ``await`` suspendible entre medias: lo que
        llegue después arranca otro turno en vez de quedar aceptado y perdido.
        """
        pendientes = await turno.cola.pendientes()
        self._soltar(turno)
        payload: dict[str, Any] = {"error_clase": error_clase}
        if pendientes:
            payload["no_incorporados"] = turno.reescribir("\n".join(m.content for m in pendientes))
        turno.emitir("turn.failed", payload)

    def _soltar(self, turno: _Turno) -> None:
        """Solo el turno dueño de la clave la suelta (uno nuevo puede haberla tomado ya)."""
        if self._activos.get(turno.clave) is turno:
            del self._activos[turno.clave]


def _invalida_voz(error: str, detalle: str) -> ErrorApi:
    return ErrorApi(422, error, detalle)


def parsear_datos(crudo: str) -> dict[str, Any]:
    """El JSON de ``datos`` como objeto; 422 si no lo es."""
    try:
        datos = json.loads(crudo)
    except ValueError:
        raise _invalida("datos: no es un JSON válido") from None
    if not isinstance(datos, dict):
        raise _invalida("datos: debe ser un objeto JSON")
    return datos


def validar_texto(bruto: object) -> str | None:
    if bruto is None:
        return None
    if not isinstance(bruto, str):
        raise _invalida("texto: debe ser una cadena")
    if len(bruto) > TEXTO_MAXIMO:
        raise _invalida(f"texto: máximo {TEXTO_MAXIMO} caracteres")
    return bruto if bruto.strip() else None


__all__ = [
    "GestorEfimeros",
    "HISTORIAL_MAX_BYTES",
    "HISTORIAL_MAX_MENSAJES",
    "TracerSinContenido",
    "parsear_datos",
    "validar_eph_id",
    "validar_texto",
]
