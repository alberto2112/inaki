"""Borrar una sesión persistente: el contexto desaparece de la base de datos (S2).

``DELETE /v1/sessions/{id}?consolidar=si|no``. Sin ``consolidar`` y con datos sin consolidar
no se borra nada: ``409 sin_consolidar`` con ``pendientes`` (la app pregunta "Aprender y
borrar · Borrar sin aprender · Cancelar"). Orden del borrado, que borra TODO lo que la sesión
posee y nada más:

0. marcar la sesión como "borrándose" (``GestorTurnos``): mientras dure, un mensaje en vuelo
   se rechaza con ``409 sesion_borrandose``, y uno que llegue tras el borrado, con 404;
1. cancelar el turno vivo y esperar a que termine (con tope: ``409 turno_en_curso``, nunca
   un borrado a medias) — ANTES de consolidar, para que vea las filas finales. Sin
   ``consolidar``, si había turno se vuelve a medir ``pendientes`` tras la espera: lo que el
   turno escribió al cancelarse no se borra sin preguntar (``409 sin_consolidar``);
2. consolidar (solo ``consolidar=si``): si falla, ``502 consolidacion_fallida`` y no se borra;
3. ``history.db``: ``clear`` del scope. NO toca ``conversation_identity``: de ahí se recupera
   el dueño cuando llega un ``bg-N`` a una sesión ya borrada;
4. ficheros: filas de la sesión y, solo si ninguna otra fila (de nadie) usa esa ruta, el
   fichero en disco (el almacén es por sha256 y se comparte);
5. eventos durables, cursor de leído y fila de ``sesiones`` (una transacción): los eventos
   llevan el contenido de la conversación;
6. ``session.deleted`` durable a todos los dispositivos del usuario.

La fila de ``sesiones`` se borra la última: si algo falla a mitad, un reintento converge
(el historial vacío ya no tiene pendientes) en vez de dejar una sesión fantasma sin datos.

La Bandeja se borra como cualquier sesión y se recrea sola en el siguiente listado.

Las delegaciones en vuelo (``bg-N``) de la sesión borrada NO se cancelan (decisión): su
resultado sigue llegando a la Bandeja del usuario con la nota (camino de entrega proactiva,
vía ``conversation_identity``). Su turno de entrega puede dejar unas filas en el scope
borrado de ``history.db``; la app no las ve (la sesión ya no existe).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from inaki.channels.gateway.auth import CANAL
from inaki.channels.gateway.errores import ErrorApi
from inaki.channels.gateway.ficheros import SqliteFicheros
from inaki.channels.gateway.hub import HubEventos
from inaki.channels.gateway.ports import AgenteAlcanzable
from inaki.channels.gateway.sesiones import Sesion, SqliteSesiones
from inaki.channels.gateway.turnos import GestorTurnos
from inaki.shared.identity import IdentityScope

logger = logging.getLogger(__name__)

ESPERA_TURNO_SEGUNDOS = 30.0
"""Cuánto espera el borrado a que termine el turno cancelado antes de rendirse con 409."""


class ServicioBorrado:
    def __init__(
        self,
        *,
        sesiones: SqliteSesiones,
        ficheros: SqliteFicheros,
        hub: HubEventos,
        turnos: GestorTurnos,
        agentes: Mapping[str, AgenteAlcanzable],
        espera_turno: float = ESPERA_TURNO_SEGUNDOS,
    ) -> None:
        self._sesiones = sesiones
        self._ficheros = ficheros
        self._hub = hub
        self._turnos = turnos
        self._agentes = agentes
        self._espera = espera_turno

    async def borrar(self, sesion: Sesion, consolidar: bool | None) -> bool:
        """Borra la sesión del usuario y devuelve si se consolidó antes.

        ``consolidar``: ``True`` aprende antes de borrar, ``False`` borra sin aprender y
        ``None`` (sin parámetro) borra solo si no hay nada sin consolidar.

        Raises:
            ErrorApi: ``409 sin_consolidar`` (con ``pendientes``), ``409 turno_en_curso`` o
                ``502 consolidacion_fallida``. Con cualquiera de ellos no se borró nada.
        """
        # La marca va ANTES de cancelar: desde aquí nadie lanza trabajo nuevo sobre la sesión
        # (un mensaje en vuelo recibe 409 ``sesion_borrandose``) y se suelta pase lo que pase.
        self._turnos.marcar_borrando(sesion)
        try:
            return await self._borrar(sesion, consolidar)
        finally:
            self._turnos.soltar_borrando(sesion)

    async def _borrar(self, sesion: Sesion, consolidar: bool | None) -> bool:
        agente = self._agentes[sesion.agent_id]
        sid = sesion.session_id
        conversacion = IdentityScope(CANAL, sid)
        consolidador = agente.consolidate_memory

        if consolidar is None and consolidador is not None:
            # Antes de cancelar nada: si el usuario va a decidir, su turno sigue vivo.
            await self._exigir_consolidado(consolidador, conversacion)

        corria = self._turnos.tiene_turnos(sesion)
        corria = await self._turnos.cancelar(sesion) or corria
        if not await self._turnos.esperar_sesion(sesion, self._espera):
            raise ErrorApi(
                409, "turno_en_curso", "El turno de la sesión no terminó a tiempo: reintentá."
            )
        if corria and consolidar is None and consolidador is not None:
            # El turno cancelado pudo dejar filas después de la primera medida: preguntar de nuevo.
            await self._exigir_consolidado(consolidador, conversacion)

        consolidado = False
        if consolidar and consolidador is not None:
            try:
                await consolidador.execute(conversacion=conversacion)
            except Exception as exc:  # noqa: BLE001 — se clasifica; nunca str(exc) al cliente
                logger.error(
                    "Gateway: la consolidación previa al borrado de la sesión %s falló (%s)",
                    sid,
                    type(exc).__name__,
                    exc_info=exc,
                )
                raise ErrorApi(
                    502,
                    "consolidacion_fallida",
                    "No se pudo consolidar la sesión: no se borró nada.",
                ) from None
            consolidado = True

        await agente.history.clear_history(CANAL, sid)
        directorio = Path(agente.agent_config.workspace.path).expanduser().resolve() / "gateway"
        await self._ficheros.borrar_sesion_con_disco(sesion.usuario_id, sid, directorio)
        await self._sesiones.borrar(sesion.usuario_id, sid)
        await self._hub.publicar(sesion.usuario_id, "session.deleted", {"session_id": sid}, True)
        return consolidado

    @staticmethod
    async def _exigir_consolidado(consolidador: Any, conversacion: IdentityScope) -> None:
        pendientes = await consolidador.pendientes(conversacion)
        if pendientes > 0:
            raise ErrorApi(
                409,
                "sin_consolidar",
                "La sesión tiene mensajes sin consolidar en la memoria.",
                {"pendientes": pendientes},
            )
