"""Hub SSE: fan-out por usuario a todos sus dispositivos, con durables y retención.

Lo transitorio también puede ir a UN dispositivo (``publish_to_device``): una llamada
de tool de dispositivo (``device.tool_call``) solo la recibe el teléfono que la ejecuta.

Un suscriptor por conexión abierta. ``publish`` persiste ANTES de repartir cuando el
evento es durable (así un reconectado lo recupera con ``Last-Event-ID``); lo transitorio
se reparte y se olvida. ``open_stream`` devuelve el iterador de chunks SSE que sirve la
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
from weakref import WeakValueDictionary

from inaki.channels.gateway.sessions import SqliteSessions

logger = logging.getLogger(__name__)

DURABLE_TYPES = frozenset(
    {
        "folders.changed",
        "message.created",
        "messages.taken",
        "messages.truncated",
        "messages.withdrawn",
        "session.created",
        "session.updated",
        "session.deleted",
        "turn.finished",
        "turn.failed",
        "unread.changed",
    }
)
TRANSIENT_TYPES = frozenset(
    {
        "turn.started",
        "turn.thinking",
        "turn.intermediate",
        "tool.started",
        "tool.finished",
        "inflight.ack",
        "secret.notice",
        "resync",
        "server.restarting",
        "device.tool_call",
        "device.tool_cancel",
    }
)
DEVICE_TYPES = frozenset({"device.tool_call", "device.tool_cancel"})
"""Transitorios que van a UN dispositivo, nunca en fan-out a todo el usuario."""

_MAX_PENDING = 1000
"""Eventos sin consumir por conexión. Un cliente que no lee se corta (reconecta y
recupera lo durable con ``Last-Event-ID``) en vez de crecer sin tope en memoria."""

_CLOSE = object()

Current = Callable[[], Awaitable[bool]]


def format_event(kind: str, payload: dict[str, Any], seq: int | None) -> str:
    """Un evento SSE. ``id`` SOLO en los durables."""
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    head = f"id: {seq}\n" if seq is not None else ""
    return f"event: {kind}\ndata: {data}\n{head}\n"


class _Stream:
    """Iterador SSE cuyo ``aclose`` libera al suscriptor aunque nunca haya arrancado.

    Un generador sin iniciar no ejecuta su ``finally``; por eso el registro se libera
    acá, de forma idempotente, además de en el propio generador.
    """

    def __init__(
        self, generator: AsyncGenerator[str, None], release: Callable[[], None] | None = None
    ) -> None:
        self._generator = generator
        self._release = release

    def __aiter__(self) -> _Stream:
        return self

    async def __anext__(self) -> str:
        return await self._generator.__anext__()

    async def aclose(self) -> None:
        if self._release is not None:
            self._release()
        await self._generator.aclose()


class _Subscriber:
    def __init__(self, device_id: str | None, order: int) -> None:
        self.tail: asyncio.Queue[Any] = asyncio.Queue(maxsize=_MAX_PENDING)
        self.device_id = device_id
        self.removed = False
        """Se le quitó el acceso: recibe lo que tenía en cola y se cierra."""
        self.order = order
        """Orden de apertura (creciente): el flujo más nuevo tiene el número más alto."""


class EventHub:
    def __init__(
        self,
        sessions: SqliteSessions,
        *,
        retention_hours: int,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._sessions = sessions
        self._retention = timedelta(hours=retention_hours)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._subs: dict[str, set[_Subscriber]] = {}
        self._openings = 0
        # Dispositivos a los que se quitó el acceso: su ``device_id`` no vuelve a usarse, y lo
        # que ya se había autenticado cuando se quitaron no puede abrirles otro flujo.
        self._removed: set[str] = set()
        self._closed = False
        # Persistir + repartir en orden: dos durables concurrentes llegan en orden de ``seq``.
        self._order = asyncio.Lock()
        # sesión -> su candado; vive mientras alguien lo tenga en la mano.
        self._session_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def session_lock(self, session_id: str) -> asyncio.Lock:
        """Ordena los eventos de los mensajes en cola de UNA sesión.

        Guardar un mensaje y anunciarlo son dos pasos: con este candado, que el agente lo haya
        leído (``messages.taken``) o que se haya retirado (``messages.withdrawn``) no se
        publica antes que su ``message.created``.
        """
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = self._session_locks[session_id] = asyncio.Lock()
        return lock

    # --- publicar -----------------------------------------------------------------

    @overload
    async def publish(
        self, user_id: str, kind: str, payload: dict[str, Any], durable: Literal[True]
    ) -> int: ...

    @overload
    async def publish(
        self, user_id: str, kind: str, payload: dict[str, Any], durable: Literal[False] = ...
    ) -> None: ...

    async def publish(
        self, user_id: str, kind: str, payload: dict[str, Any], durable: bool = False
    ) -> int | None:
        """Reparte ``tipo`` a todos los dispositivos del usuario; devuelve el ``seq`` si es durable."""
        if kind not in DURABLE_TYPES | TRANSIENT_TYPES:
            raise ValueError(f"Tipo de evento desconocido: {kind!r}")
        if kind in DEVICE_TYPES:
            raise ValueError(f"El evento {kind!r} va a un dispositivo: publicar_a_dispositivo.")
        if durable != (kind in DURABLE_TYPES):
            raise ValueError(
                f"El evento {kind!r} {'es' if kind in DURABLE_TYPES else 'no es'} durable."
            )
        if not durable:
            self._distribute(user_id, (kind, payload, None))
            return None
        async with self._order:
            seq = await self._sessions.add_event(user_id, kind, payload, self._clock())
            self._distribute(user_id, (kind, payload, seq))
        return seq

    def publish_to_device(
        self, user_id: str, device_id: str, kind: str, payload: dict[str, Any]
    ) -> int:
        """Reparte un transitorio SOLO a los flujos de ``device_id``. Devuelve a cuántos llegó.

        ``0`` = el dispositivo no tiene flujo abierto: el llamador decide qué hacer.
        """
        if kind not in DEVICE_TYPES:
            raise ValueError(f"El evento {kind!r} no es de dispositivo.")
        delivered = 0
        for subscriptions in list(self._subs.get(user_id, ())):
            if subscriptions.device_id == device_id:
                self._enqueue(user_id, subscriptions, (kind, payload, None))
                delivered += 1
        return delivered

    def close_device(self, user_id: str, device_id: str) -> None:
        """Cierra ya los flujos de un dispositivo al que se le quitó el acceso, para siempre.

        Recibe antes lo que tenía pendiente, y deja de contar como conectado en el acto.
        """
        self._removed.add(device_id)
        for subscriptions in list(self._subs.get(user_id, ())):
            if subscriptions.device_id == device_id:
                subscriptions.removed = True
                self._enqueue(user_id, subscriptions, _CLOSE)
                self._forget(user_id, subscriptions)

    def is_removed(self, device_id: str) -> bool:
        """``True`` si ``close_device`` le quitó el acceso."""
        return device_id in self._removed

    def connected_devices(self, user_id: str) -> list[str]:
        """``device_id`` con flujo abierto del usuario, del conectado más recientemente al más viejo."""
        last: dict[str, int] = {}
        for subscriptions in self._subs.get(user_id, ()):
            if subscriptions.device_id is not None:
                last[subscriptions.device_id] = max(
                    last.get(subscriptions.device_id, -1), subscriptions.order
                )
        return sorted(last, key=lambda d: last[d], reverse=True)

    def connected_device_owners(self) -> dict[str, str]:
        """``device_id`` → usuario, de cada dispositivo con algún flujo abierto."""
        return {
            subscriptions.device_id: user_id
            for user_id, collection in self._subs.items()
            for subscriptions in collection
            if subscriptions.device_id is not None
        }

    def _distribute(self, user_id: str, item: tuple[str, dict[str, Any], int | None]) -> None:
        for subscriptions in list(self._subs.get(user_id, ())):
            self._enqueue(user_id, subscriptions, item)

    def _enqueue(self, user_id: str, subscriptions: _Subscriber, item: object) -> None:
        try:
            subscriptions.tail.put_nowait(item)
        except asyncio.QueueFull:
            # Cliente que no consume: se corta; al reconectar recupera lo durable.
            logger.warning("Un flujo SSE no consume y se cierra (usuario %s).", user_id)
            self._forget(user_id, subscriptions)
            while not subscriptions.tail.empty():
                subscriptions.tail.get_nowait()
            subscriptions.tail.put_nowait(_CLOSE)

    def _forget(self, user_id: str, subscriptions: _Subscriber) -> None:
        collection = self._subs.get(user_id)
        if collection is None:
            return
        collection.discard(subscriptions)
        if not collection:
            del self._subs[user_id]

    def subscribers(self, user_id: str) -> int:
        return len(self._subs.get(user_id, ()))

    # --- flujo --------------------------------------------------------------------

    def open_stream(
        self,
        user_id: str,
        last_event_id: int | None,
        current: Current,
        heartbeat_seconds: float,
        resync: bool = False,
        device_id: str | None = None,
    ) -> _Stream:
        """Registra la conexión YA (antes del primer ``anext``) y devuelve sus chunks SSE.

        Registrar de inmediato evita perder lo que se publique entre abrir y empezar a
        leer: la reproducción y lo vivo se reconcilian por ``seq`` en ``_iterate``.
        ``resync=True`` (un ``Last-Event-ID`` inválido) fuerza el aviso ``resync``.
        ``device_id`` identifica la conexión para lo que va a un solo dispositivo.
        """
        if self._closed or device_id in self._removed:
            return _Stream(self._empty())
        self._openings += 1
        subscriptions = _Subscriber(device_id, self._openings)
        self._subs.setdefault(user_id, set()).add(subscriptions)
        return _Stream(
            self._iterate(
                subscriptions, user_id, last_event_id, current, heartbeat_seconds, resync
            ),
            lambda: self._forget(user_id, subscriptions),
        )

    @staticmethod
    async def _empty() -> AsyncGenerator[str, None]:
        return
        yield  # pragma: no cover — hace de esto un generador

    async def _iterate(
        self,
        subscriptions: _Subscriber,
        user_id: str,
        last_event_id: int | None,
        current: Current,
        heartbeat_seconds: float,
        resync: bool,
    ) -> AsyncGenerator[str, None]:
        try:
            last = 0
            if resync:
                yield format_event("resync", {}, None)
            elif last_event_id is not None:
                events = await self._sessions.events_since(user_id, last_event_id)
                # La retención se lee DESPUÉS de los eventos: una purga que corra en medio
                # se ve acá y nunca deja un hueco silencioso.
                purged = await self._sessions.purged_until()
                # Un id que esta base nunca asignó viene de antes de restaurar un backup: los
                # eventos nuevos vuelven a usar esos ``seq`` y se descartarían por ya vistos.
                ahead = last_event_id > await self._sessions.highest_seq()
                if ahead or (purged > 0 and last_event_id <= purged):
                    # La retención ya se llevó algo que el cliente podría no haber visto.
                    yield format_event("resync", {}, None)
                else:
                    last = last_event_id
                    for event in events:
                        last = event.seq
                        yield format_event(event.kind, event.payload, event.seq)
            verified = time.monotonic()
            while True:
                try:
                    item = await asyncio.wait_for(
                        subscriptions.tail.get(), timeout=heartbeat_seconds
                    )
                except TimeoutError:
                    # Latido: aprovecha para confirmar que el vínculo sigue vivo; si un
                    # ``unlink``/``revoke`` lo cortó, el flujo se cierra acá.
                    if subscriptions.removed:
                        continue  # el cierre ya está en la cola, detrás de lo pendiente
                    if not await current():
                        return
                    verified = time.monotonic()
                    yield ": ping\n\n"
                    continue
                if item is _CLOSE:
                    return
                # Con tráfico continuo el timeout nunca salta: se revalida por tiempo
                # transcurrido, como mucho cada ``heartbeat_seconds``. Al quitado no: lo que le
                # queda en cola es de antes (entre ello, cancelar lo que estaba haciendo).
                if not subscriptions.removed and time.monotonic() - verified >= heartbeat_seconds:
                    if not await current():
                        return
                    verified = time.monotonic()
                kind, payload, seq = item
                if seq is not None and seq <= last:
                    continue  # ya salió en la reproducción
                yield format_event(kind, payload, seq)
        finally:
            self._forget(user_id, subscriptions)

    # --- cierre y retención -------------------------------------------------------

    async def close(self) -> None:
        """Avisa ``server.restarting`` a todos y termina sus flujos. Idempotente."""
        if self._closed:
            return
        self._closed = True
        for user_id, collection in list(self._subs.items()):
            for subscriptions in list(collection):
                self._enqueue(user_id, subscriptions, ("server.restarting", {}, None))
                self._enqueue(user_id, subscriptions, _CLOSE)
        # Un ``yield`` al loop para que los flujos entreguen el aviso antes de que el
        # llamador apague el servidor.
        await asyncio.sleep(0)

    def reopen(self) -> None:
        self._closed = False

    async def purge(self) -> int:
        """Borra los durables más viejos que la retención. Devuelve cuántos."""
        return await self._sessions.purge_events(self._clock() - self._retention)

    async def purge_loop(self, every_seconds: float = 3600.0) -> None:
        """Purga al arrancar y luego cada ``every_seconds``. Se cancela en ``stop()``."""
        while True:
            try:
                deleted_items = await self.purge()
                if deleted_items:
                    logger.info("Gateway: %d eventos vencidos purgados.", deleted_items)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — la purga no puede tumbar el canal
                logger.exception("Gateway: falló la purga de eventos; se reintenta luego.")
            with contextlib.suppress(TimeoutError):
                await asyncio.sleep(every_seconds)
