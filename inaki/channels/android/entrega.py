"""Entrega proactiva: lo que el agente dice por su cuenta (recordatorios, ``bg-N``, ``channel_send``).

Es el lado "dónde cae" del outbound de Android. El ``chat_id`` que llega es:

- ``"<usuario>/<sesion>"``: esa sesión (un recordatorio agendado desde ella);
- ``"<usuario>"``: la Bandeja del agente para ese usuario;
- ``"<sesion>"`` pelada: lo que manda la cola de ``bg-N`` (``task.chat_id`` es la sesión).

Una sesión borrada, ajena o de otro agente NO se pierde ni se filtra: el aviso cae en la
Bandeja con una nota que dice por qué.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone

from inaki.channels.android.auth import CANAL
from inaki.channels.android.hub import HubEventos
from inaki.channels.android.mensajes import buscar_id_reciente, mensaje_json
from inaki.channels.android.ports import AgenteAlcanzable
from inaki.channels.android.servicio import ServicioSesiones
from inaki.channels.android.sesiones import Sesion, SqliteSesiones
from inaki.channels.android.store import SqliteDispositivos
from inaki.kernel.domain.identity import UsuarioResuelto
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.shared.identity import CANAL_USUARIO
from inaki.shared.message import Message, Role

NOTA_SESION_PERDIDA = "(La sesión a la que iba este aviso ya no existe: te lo dejo en la Bandeja.)"


class EntregaProactiva:
    def __init__(
        self,
        *,
        sesiones: SqliteSesiones,
        servicio: ServicioSesiones,
        hub: HubEventos,
        store: SqliteDispositivos,
        identity_gate: IIdentityGate,
        agentes: Mapping[str, AgenteAlcanzable],
        reloj: Callable[[], datetime] | None = None,
    ) -> None:
        self._sesiones = sesiones
        self._servicio = servicio
        self._hub = hub
        self._store = store
        self._gate = identity_gate
        self._agentes = agentes
        self._reloj = reloj or (lambda: datetime.now(timezone.utc))

    async def entregar(
        self,
        *,
        agent_id: str,
        history: IHistoryStore,
        chat_id: str,
        text: str,
        record_history: bool,
    ) -> None:
        """Deja ``text`` como mensaje del asistente en la sesión destino y avisa por SSE.

        Con ``record_history=True`` escribe también en ``history.db`` (el llamador no es
        dueño del rastro); con ``False`` solo anuncia lo que ya persistió otro.

        Raises:
            ValueError: ``chat_id`` malformado, agente que no declara el canal, usuario
                inexistente (sin dispositivo Android) o sin permiso sobre el agente.
        """
        if agent_id not in self._agentes:
            raise ValueError(f"El agente '{agent_id}' no declara channels.android.")
        usuario_id, session_id = await self._partir(agent_id, history, chat_id)
        usuario = await self._buscar_usuario(usuario_id)
        if usuario is None:
            raise ValueError(
                f"El usuario '{usuario_id}' no existe o no tiene un dispositivo Android vinculado."
            )
        if not usuario.permite(agent_id):
            raise ValueError(
                f"El usuario '{usuario_id}' no tiene permitido el agente '{agent_id}'."
            )

        sesion = await self._sesion_destino(usuario_id, agent_id, session_id)
        perdida = session_id is not None and (sesion.session_id != session_id)
        contenido = f"{NOTA_SESION_PERDIDA}\n\n{text}" if perdida else text

        mensaje = Message(role=Role.ASSISTANT, content=contenido, timestamp=self._reloj())
        id_fila: int | None
        if record_history:
            id_fila = await history.append(
                agent_id, mensaje, channel=CANAL, chat_id=sesion.session_id
            )
        else:
            id_fila = await buscar_id_reciente(
                history, agent_id, sesion.session_id, Role.ASSISTANT, contenido
            )
        await self._sesiones.tocar(usuario_id, sesion.session_id, self._reloj())
        await self._hub.publicar(
            usuario_id,
            "message.created",
            {"session_id": sesion.session_id, "message": mensaje_json(id_fila, mensaje)},
            True,
        )

    async def _partir(
        self, agent_id: str, history: IHistoryStore, chat_id: str
    ) -> tuple[str, str | None]:
        """``(usuario, sesion | None)`` del destino; ``ValueError`` si no tiene forma."""
        destino = chat_id.strip()
        if not destino:
            raise ValueError("El destino de Android no puede ser vacío.")
        if "/" in destino:
            usuario_id, _, session_id = destino.partition("/")
            if not usuario_id.strip() or not session_id.strip() or "/" in session_id:
                raise ValueError(
                    f"Destino de Android inválido: '{destino}'. "
                    "Usá '<usuario>' o '<usuario>/<sesion>'."
                )
            return usuario_id, session_id
        # Sin barra: ``bg-N`` manda la session_id pelada; si no es una sesión de este
        # agente, es el id del usuario (Bandeja).
        sesion = await self._sesiones.obtener_por_id(destino)
        if sesion is not None and sesion.agent_id == agent_id:
            return sesion.usuario_id, sesion.session_id
        # Sin sesión viva: ¿era una sesión borrada? Su dueño sigue guardado en
        # ``conversation_identity`` (borrar la sesión no lo toca) y el aviso va a su Bandeja.
        identidad = await history.load_identity(agent_id, CANAL, destino)
        if identidad is not None and identidad.channel == CANAL_USUARIO:
            return identidad.chat_id, destino
        return destino, None

    async def _sesion_destino(
        self, usuario_id: str, agent_id: str, session_id: str | None
    ) -> Sesion:
        if session_id is not None:
            sesion = await self._sesiones.obtener(usuario_id, session_id)
            if sesion is not None and sesion.agent_id == agent_id:
                return sesion
        return await self._servicio.bandeja(usuario_id, agent_id)

    async def _buscar_usuario(self, usuario_id: str) -> UsuarioResuelto | None:
        """La compuerta resuelve puertas, no usuarios: se recorren las del canal."""
        for device_id in await self._store.listar_ids():
            usuario = await self._gate.resolver(CANAL, device_id)
            if usuario is not None and usuario.usuario_id == usuario_id:
                return usuario
        return None
