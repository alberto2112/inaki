"""Casos de uso de sesiones: crear, listar, renombrar, leídos, instrucciones y la Bandeja.

Es la API que el resto del canal (turno, proactivos) reutiliza: ``bandeja()`` entrega la
Bandeja de ``(usuario, agente)`` creándola —y avisando ``session.created``— la primera vez.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import Any

from inaki.channels.gateway.hub import HubEventos
from inaki.channels.gateway.sesiones import (
    TIPO_BANDEJA,
    TIPO_PERSISTENTE,
    Sesion,
    SqliteSesiones,
)


class SesionNoEncontradaError(Exception):
    """La sesión no existe o es de otro usuario (indistinguibles a propósito)."""


class BandejaNoRenombrableError(Exception):
    """La Bandeja tiene título fijo."""


def sesion_a_json(sesion: Sesion, no_leidos: int = 0) -> dict[str, Any]:
    return {
        "session_id": sesion.session_id,
        "agent_id": sesion.agent_id,
        "tipo": sesion.tipo,
        "titulo": sesion.titulo,
        "creada": sesion.creada.isoformat(),
        "actualizada": sesion.actualizada.isoformat(),
        "no_leidos": no_leidos,
    }


class InstruccionesDeSesion:
    """Fuente de instrucciones por conversación del canal (``IInstruccionesDeConversacion``).

    El ``chat_id`` de un turno del gateway es la ``session_id``. Una id que no es de una
    sesión persistente (un turno efímero) no tiene instrucciones.
    """

    def __init__(self, sesiones: SqliteSesiones) -> None:
        self._sesiones = sesiones

    async def instrucciones(self, chat_id: str) -> str:
        return await self._sesiones.instrucciones(chat_id)


class ServicioSesiones:
    def __init__(
        self,
        sesiones: SqliteSesiones,
        hub: HubEventos,
        reloj: Callable[[], datetime] | None = None,
    ) -> None:
        self._sesiones = sesiones
        self._hub = hub
        self._reloj = reloj or (lambda: datetime.now(timezone.utc))

    async def bandeja(self, usuario_id: str, agent_id: str) -> Sesion:
        """La Bandeja de ``(usuario, agente)``; la crea (y avisa) la primera vez.

        El llamador ya validó que el usuario tenga permitido el agente.
        """
        sesion, creada = await self._sesiones.asegurar_bandeja(usuario_id, agent_id, self._reloj())
        if creada:
            await self._hub.publicar(
                usuario_id, "session.created", {"session": sesion_a_json(sesion)}, True
            )
        return sesion

    async def crear(self, usuario_id: str, agent_id: str) -> Sesion:
        sesion = await self._sesiones.crear(
            usuario_id, agent_id, TIPO_PERSISTENTE, None, self._reloj()
        )
        await self._hub.publicar(
            usuario_id, "session.created", {"session": sesion_a_json(sesion)}, True
        )
        return sesion

    async def listar(
        self, usuario_id: str, agentes_permitidos: Iterable[str]
    ) -> list[tuple[Sesion, int]]:
        """Sesiones del usuario con sus no leídos; crea la Bandeja de cada agente permitido."""
        permitidos = set(agentes_permitidos)
        for agent_id in sorted(permitidos):
            await self.bandeja(usuario_id, agent_id)
        no_leidos = await self._sesiones.no_leidos(usuario_id)
        return [
            (s, no_leidos.get(s.session_id, 0))
            for s in await self._sesiones.listar(usuario_id)
            if s.agent_id in permitidos
        ]

    async def obtener(self, usuario_id: str, session_id: str) -> Sesion:
        sesion = await self._sesiones.obtener(usuario_id, session_id)
        if sesion is None:
            raise SesionNoEncontradaError(session_id)
        return sesion

    async def renombrar(self, usuario_id: str, session_id: str, titulo: str) -> Sesion:
        actual = await self.obtener(usuario_id, session_id)
        if actual.tipo == TIPO_BANDEJA:
            raise BandejaNoRenombrableError(session_id)
        nueva = await self._sesiones.renombrar(usuario_id, session_id, titulo, self._reloj())
        if nueva is None:  # se borró entre medias
            raise SesionNoEncontradaError(session_id)
        no_leidos = (await self._sesiones.no_leidos(usuario_id)).get(session_id, 0)
        await self._hub.publicar(
            usuario_id, "session.updated", {"session": sesion_a_json(nueva, no_leidos)}, True
        )
        return nueva

    async def fijar_no_leida(self, usuario_id: str, session_id: str, no_leida: bool) -> int:
        """Fija el estado (no lo alterna), así repetirlo da lo mismo: ``True`` marca la
        sesión como no leída; ``False`` la deja leída hasta el último evento. Avisa y
        devuelve los no leídos."""
        await self.obtener(usuario_id, session_id)
        if no_leida:
            await self._sesiones.marcar_no_leida(usuario_id, session_id)
        else:
            seq = await self._sesiones.ultimo_seq(usuario_id)
            await self._sesiones.marcar_leido(usuario_id, session_id, seq)
        no_leidos = (await self._sesiones.no_leidos(usuario_id)).get(session_id, 0)
        await self._hub.publicar(
            usuario_id, "unread.changed", {"session_id": session_id, "no_leidos": no_leidos}, True
        )
        return no_leidos

    async def obtener_instrucciones(self, usuario_id: str, session_id: str) -> str:
        sesion = await self.obtener(usuario_id, session_id)
        return await self._sesiones.instrucciones(sesion.session_id)

    async def fijar_instrucciones(self, usuario_id: str, session_id: str, texto: str) -> str:
        """Fija (no acumula) las instrucciones de la sesión; ``""`` las borra. Devuelve
        las que quedaron. La Bandeja también las admite."""
        await self.obtener(usuario_id, session_id)
        await self._sesiones.fijar_instrucciones(usuario_id, session_id, texto)
        return await self._sesiones.instrucciones(session_id)

    async def marcar_leido(self, usuario_id: str, session_id: str, seq: int) -> int:
        """Avanza el cursor de leído (nunca retrocede), avisa y devuelve los no leídos."""
        await self.obtener(usuario_id, session_id)
        await self._sesiones.marcar_leido(usuario_id, session_id, seq)
        no_leidos = (await self._sesiones.no_leidos(usuario_id)).get(session_id, 0)
        await self._hub.publicar(
            usuario_id, "unread.changed", {"session_id": session_id, "no_leidos": no_leidos}, True
        )
        return no_leidos
