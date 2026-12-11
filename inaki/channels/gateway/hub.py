"""Hub SSE: fan-out por usuario a todos sus dispositivos, con durables y retención.

Lo transitorio también puede ir a UN dispositivo (``publicar_a_dispositivo``): una llamada
de tool de dispositivo (``device.tool_call``) solo la recibe el teléfono que la ejecuta.

Un suscriptor por conexión abierta. ``publicar`` persiste ANTES de repartir cuando el
evento es durable (así un reconectado lo recupera con ``Last-Event-ID``); lo transitorio
se reparte y se olvida. ``abrir_flujo`` devuelve el iterador de chunks SSE que sirve la
ruta ``/v1/events``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, overload

from inaki.channels.gateway.sesiones import SqliteSesiones

logger = logging.getLogger(__name__)

TIPOS_DURABLES = frozenset(
    {
        "message.created",
        "session.created",
        "session.updated",
        "session.deleted",
        "turn.finished",
        "turn.failed",
        "unread.changed",
    }
)
TIPOS_TRANSITORIOS = frozenset(
    {
        "turn.started",
        "turn.thinking",
        "turn.intermediate",
        "tool.started",
        "tool.finished",
        "inflight.ack",
        "resync",
        "server.restarting",
        "device.tool_call",
    }
)
TIPOS_DE_DISPOSITIVO = frozenset({"device.tool_call"})
"""Transitorios que van a UN dispositivo, nunca en fan-out a todo el usuario."""

_MAX_PENDIENTES = 1000
"""Eventos sin consumir por conexión. Un cliente que no lee se corta (reconecta y
recupera lo durable con ``Last-Event-ID``) en vez de crecer sin tope en memoria."""

_CERRAR = object()

Vigente = Callable[[], Awaitable[bool]]


def formatear_evento(tipo: str, payload: dict[str, Any], seq: int | None) -> str:
    """Un evento SSE. ``id`` SOLO en los durables."""
    datos = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    cabeza = f"id: {seq}\n" if seq is not None else ""
    return f"event: {tipo}\ndata: {datos}\n{cabeza}\n"


class _Flujo:
    """Iterador SSE cuyo ``aclose`` libera al suscriptor aunque nunca haya arrancado.

    Un generador sin iniciar no ejecuta su ``finally``; por eso el registro se libera
    acá, de forma idempotente, además de en el propio generador.
    """

    def __init__(
        self, generador: AsyncGenerator[str, None], liberar: Callable[[], None] | None = None
    ) -> None:
        self._generador = generador
        self._liberar = liberar

    def __aiter__(self) -> _Flujo:
        return self

    async def __anext__(self) -> str:
        return await self._generador.__anext__()

    async def aclose(self) -> None:
        if self._liberar is not None:
            self._liberar()
        await self._generador.aclose()


class _Suscriptor:
    def __init__(self, device_id: str | None, orden: int) -> None:
        self.cola: asyncio.Queue[Any] = asyncio.Queue(maxsize=_MAX_PENDIENTES)
        self.device_id = device_id
        self.orden = orden
        """Orden de apertura (creciente): el flujo más nuevo tiene el número más alto."""


class HubEventos:
    def __init__(
        self,
        sesiones: SqliteSesiones,
        *,
        retencion_horas: int,
        reloj: Callable[[], datetime] | None = None,
    ) -> None:
        self._sesiones = sesiones
        self._retencion = timedelta(hours=retencion_horas)
        self._reloj = reloj or (lambda: datetime.now(timezone.utc))
        self._subs: dict[str, set[_Suscriptor]] = {}
        self._aperturas = 0
        self._cerrado = False
        # Persistir + repartir en orden: dos durables concurrentes llegan en orden de ``seq``.
        self._orden = asyncio.Lock()

    # --- publicar -----------------------------------------------------------------

    @overload
    async def publicar(
        self, usuario_id: str, tipo: str, payload: dict[str, Any], durable: Literal[True]
    ) -> int: ...

    @overload
    async def publicar(
        self, usuario_id: str, tipo: str, payload: dict[str, Any], durable: Literal[False] = ...
    ) -> None: ...

    async def publicar(
        self, usuario_id: str, tipo: str, payload: dict[str, Any], durable: bool = False
    ) -> int | None:
        """Reparte ``tipo`` a todos los dispositivos del usuario; devuelve el ``seq`` si es durable."""
        if tipo not in TIPOS_DURABLES | TIPOS_TRANSITORIOS:
            raise ValueError(f"Tipo de evento desconocido: {tipo!r}")
        if tipo in TIPOS_DE_DISPOSITIVO:
            raise ValueError(f"El evento {tipo!r} va a un dispositivo: publicar_a_dispositivo.")
        if durable != (tipo in TIPOS_DURABLES):
            raise ValueError(
                f"El evento {tipo!r} {'es' if tipo in TIPOS_DURABLES else 'no es'} durable."
            )
        if not durable:
            self._repartir(usuario_id, (tipo, payload, None))
            return None
        async with self._orden:
            seq = await self._sesiones.agregar_evento(usuario_id, tipo, payload, self._reloj())
            self._repartir(usuario_id, (tipo, payload, seq))
        return seq

    def publicar_a_dispositivo(
        self, usuario_id: str, device_id: str, tipo: str, payload: dict[str, Any]
    ) -> int:
        """Reparte un transitorio SOLO a los flujos de ``device_id``. Devuelve a cuántos llegó.

        ``0`` = el dispositivo no tiene flujo abierto: el llamador decide qué hacer.
        """
        if tipo not in TIPOS_DE_DISPOSITIVO:
            raise ValueError(f"El evento {tipo!r} no es de dispositivo.")
        entregados = 0
        for sus in list(self._subs.get(usuario_id, ())):
            if sus.device_id == device_id:
                self._encolar(usuario_id, sus, (tipo, payload, None))
                entregados += 1
        return entregados

    def dispositivos_conectados(self, usuario_id: str) -> list[str]:
        """``device_id`` con flujo abierto del usuario, del conectado más recientemente al más viejo."""
        ultimo: dict[str, int] = {}
        for sus in self._subs.get(usuario_id, ()):
            if sus.device_id is not None:
                ultimo[sus.device_id] = max(ultimo.get(sus.device_id, -1), sus.orden)
        return sorted(ultimo, key=lambda d: ultimo[d], reverse=True)

    def _repartir(self, usuario_id: str, item: tuple[str, dict[str, Any], int | None]) -> None:
        for sus in list(self._subs.get(usuario_id, ())):
            self._encolar(usuario_id, sus, item)

    def _encolar(self, usuario_id: str, sus: _Suscriptor, item: object) -> None:
        try:
            sus.cola.put_nowait(item)
        except asyncio.QueueFull:
            # Cliente que no consume: se corta; al reconectar recupera lo durable.
            logger.warning("Un flujo SSE no consume y se cierra (usuario %s).", usuario_id)
            self._olvidar(usuario_id, sus)
            while not sus.cola.empty():
                sus.cola.get_nowait()
            sus.cola.put_nowait(_CERRAR)

    def _olvidar(self, usuario_id: str, sus: _Suscriptor) -> None:
        conjunto = self._subs.get(usuario_id)
        if conjunto is None:
            return
        conjunto.discard(sus)
        if not conjunto:
            del self._subs[usuario_id]

    def suscriptores(self, usuario_id: str) -> int:
        return len(self._subs.get(usuario_id, ()))

    # --- flujo --------------------------------------------------------------------

    def abrir_flujo(
        self,
        usuario_id: str,
        last_event_id: int | None,
        vigente: Vigente,
        heartbeat_segundos: float,
        resync: bool = False,
        device_id: str | None = None,
    ) -> _Flujo:
        """Registra la conexión YA (antes del primer ``anext``) y devuelve sus chunks SSE.

        Registrar de inmediato evita perder lo que se publique entre abrir y empezar a
        leer: la reproducción y lo vivo se reconcilian por ``seq`` en ``_iterar``.
        ``resync=True`` (un ``Last-Event-ID`` inválido) fuerza el aviso ``resync``.
        ``device_id`` identifica la conexión para lo que va a un solo dispositivo.
        """
        if self._cerrado:
            return _Flujo(self._vacio())
        self._aperturas += 1
        sus = _Suscriptor(device_id, self._aperturas)
        self._subs.setdefault(usuario_id, set()).add(sus)
        return _Flujo(
            self._iterar(sus, usuario_id, last_event_id, vigente, heartbeat_segundos, resync),
            lambda: self._olvidar(usuario_id, sus),
        )

    @staticmethod
    async def _vacio() -> AsyncGenerator[str, None]:
        return
        yield  # pragma: no cover — hace de esto un generador

    async def _iterar(
        self,
        sus: _Suscriptor,
        usuario_id: str,
        last_event_id: int | None,
        vigente: Vigente,
        heartbeat_segundos: float,
        resync: bool,
    ) -> AsyncGenerator[str, None]:
        try:
            ultimo = 0
            if resync:
                yield formatear_evento("resync", {}, None)
            elif last_event_id is not None:
                eventos = await self._sesiones.eventos_desde(usuario_id, last_event_id)
                # La retención se lee DESPUÉS de los eventos: una purga que corra en medio
                # se ve acá y nunca deja un hueco silencioso.
                purgado = await self._sesiones.purgado_hasta()
                if purgado > 0 and last_event_id <= purgado:
                    # La retención ya se llevó algo que el cliente podría no haber visto.
                    yield formatear_evento("resync", {}, None)
                else:
                    ultimo = last_event_id
                    for evento in eventos:
                        ultimo = evento.seq
                        yield formatear_evento(evento.tipo, evento.payload, evento.seq)
            verificado = time.monotonic()
            while True:
                try:
                    item = await asyncio.wait_for(sus.cola.get(), timeout=heartbeat_segundos)
                except TimeoutError:
                    # Latido: aprovecha para confirmar que el vínculo sigue vivo; si un
                    # ``unlink``/``revoke`` lo cortó, el flujo se cierra acá.
                    if not await vigente():
                        return
                    verificado = time.monotonic()
                    yield ": ping\n\n"
                    continue
                if item is _CERRAR:
                    return
                # Con tráfico continuo el timeout nunca salta: se revalida por tiempo
                # transcurrido, como mucho cada ``heartbeat_segundos``.
                if time.monotonic() - verificado >= heartbeat_segundos:
                    if not await vigente():
                        return
                    verificado = time.monotonic()
                tipo, payload, seq = item
                if seq is not None and seq <= ultimo:
                    continue  # ya salió en la reproducción
                yield formatear_evento(tipo, payload, seq)
        finally:
            self._olvidar(usuario_id, sus)

    # --- cierre y retención -------------------------------------------------------

    async def cerrar(self) -> None:
        """Avisa ``server.restarting`` a todos y termina sus flujos. Idempotente."""
        if self._cerrado:
            return
        self._cerrado = True
        for usuario_id, conjunto in list(self._subs.items()):
            for sus in list(conjunto):
                self._encolar(usuario_id, sus, ("server.restarting", {}, None))
                self._encolar(usuario_id, sus, _CERRAR)
        # Un ``yield`` al loop para que los flujos entreguen el aviso antes de que el
        # llamador apague el servidor.
        await asyncio.sleep(0)

    def reabrir(self) -> None:
        self._cerrado = False

    async def purgar(self) -> int:
        """Borra los durables más viejos que la retención. Devuelve cuántos."""
        return await self._sesiones.purgar_eventos(self._reloj() - self._retencion)

    async def bucle_purga(self, cada_segundos: float = 3600.0) -> None:
        """Purga al arrancar y luego cada ``cada_segundos``. Se cancela en ``stop()``."""
        while True:
            try:
                borrados = await self.purgar()
                if borrados:
                    logger.info("Gateway: %d eventos vencidos purgados.", borrados)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — la purga no puede tumbar el canal
                logger.exception("Gateway: falló la purga de eventos; se reintenta luego.")
            with contextlib.suppress(TimeoutError):
                await asyncio.sleep(cada_segundos)
