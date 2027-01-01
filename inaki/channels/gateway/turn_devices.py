"""Qué dispositivos usa un turno: el que escribió y los que el usuario eligió en ese chat.

- Un chat de la app: el ÚLTIMO dispositivo que escribió en él más los elegidos en el selector
  (``PUT /v1/sessions/{id}/devices``). Vale también para lo que vuelve solo a ese chat (un
  recordatorio, una tarea de fondo). Uno en el que ningún dispositivo escribió todavía y sin
  elegidos usa todos los conectados.
- Un chat efímero: lo mismo, con los elegidos en el cuerpo de cada turno. No se guarda nada.
- Otro canal (Telegram, el scheduler): todos los conectados del usuario.

Elegir un dispositivo no otorga nada: qué puede usar cada agente lo sigue diciendo el anuncio
de ese dispositivo. Los elegidos que son de OTRO usuario van aparte (``foreign``): acá solo se
sabe que están conectados, y ``device_tools`` decide si este usuario puede usarlos.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass

import aiosqlite

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.sessions import SqliteSessions
from inaki.shared.channel_context import TurnScope

MAX_CHOSEN_DEVICES = 20


@dataclass(frozen=True)
class ChatDevices:
    """Los dispositivos de un chat: quién escribió el último y los elegidos."""

    last: str | None = None
    chosen: tuple[str, ...] = ()


@dataclass(frozen=True)
class DevicesInUse:
    """Los de un turno, todos conectados: primero el que escribió y luego del más reciente."""

    device_ids: tuple[str, ...] = ()
    origin: str | None = None
    """El que escribió, si está conectado: adonde va una llamada que no dice cuál."""
    foreign: tuple[str, ...] = ()
    """Los elegidos que son de otro usuario. SIN comprobar: que estén acá no da permiso."""


_ephemeral: ContextVar[tuple[str, ChatDevices] | None] = ContextVar(
    "gateway_ephemeral_devices", default=None
)


def use_in_ephemeral_chat(chat_id: str, devices: ChatDevices) -> None:
    """Fija los dispositivos del chat efímero que corre en ESTA tarea."""
    _ephemeral.set((chat_id, devices))


class SqliteChatDevices:
    """La tabla ``dispositivos_sesion``: está en el esquema de ``sessions.py`` porque borrar
    una sesión borra su fila en la misma transacción."""

    def __init__(self, sessions: SqliteSessions) -> None:
        self._sessions = sessions

    async def get(self, session_id: str) -> ChatDevices:
        await self._sessions.ensure_schema()
        async with (
            aiosqlite.connect(self._sessions.path) as db,
            db.execute(
                "SELECT ultimo, elegidos FROM dispositivos_sesion WHERE session_id = ?",
                (session_id,),
            ) as cur,
        ):
            row = await cur.fetchone()
        return ChatDevices(row[0], tuple(json.loads(row[1]))) if row else ChatDevices()

    async def wrote(self, session_id: str, device_id: str) -> None:
        """``device_id`` acaba de escribir en la sesión."""
        await self._set(session_id, "ultimo", device_id)

    async def choose(self, session_id: str, device_ids: Iterable[str]) -> None:
        await self._set(session_id, "elegidos", json.dumps(list(dict.fromkeys(device_ids))))

    async def _set(self, session_id: str, column: str, value: str) -> None:
        await self._sessions.ensure_schema()
        async with aiosqlite.connect(self._sessions.path) as db:
            # Desde ``sesiones``: una que se borró mientras tanto no deja una fila huérfana.
            await db.execute(
                f"INSERT INTO dispositivos_sesion (session_id, {column}) "
                "SELECT session_id, ? FROM sesiones WHERE session_id = ? "
                f"ON CONFLICT (session_id) DO UPDATE SET {column} = excluded.{column}",
                (value, session_id),
            )
            await db.commit()


class TurnDevices:
    def __init__(self, chats: SqliteChatDevices, hub: EventHub) -> None:
        self._chats = chats
        self._hub = hub

    async def in_use(self, scope: TurnScope, user_id: str) -> DevicesInUse:
        connected = self._hub.connected_devices(user_id)
        if scope.channel != CHANNEL:
            return DevicesInUse(tuple(connected))
        ephemeral = _ephemeral.get()
        if ephemeral is not None and ephemeral[0] == scope.chat_id:
            chat = ephemeral[1]
        else:
            chat = await self._chats.get(scope.chat_id)
        if chat.last is None and not chat.chosen:
            return DevicesInUse(tuple(connected))
        origin = chat.last if chat.last in connected else None
        others = (d for d in connected if d != origin and d in chat.chosen)
        owners = self._hub.connected_device_owners()
        foreign = tuple(d for d in chat.chosen if owners.get(d, user_id) != user_id)
        return DevicesInUse((*((origin,) if origin else ()), *others), origin, foreign)
