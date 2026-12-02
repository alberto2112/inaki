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
from pathlib import Path

from inaki.channels.android.auth import CANAL
from inaki.channels.android.ficheros import AlmacenFicheros, Fichero, tipo_de_adjunto
from inaki.channels.android.hub import HubEventos
from inaki.channels.android.mensajes import (
    buscar_id_reciente,
    mensaje_json,
    referencias_de,
    referencias_de_sesion,
)
from inaki.channels.android.ports import AgenteAlcanzable
from inaki.channels.android.servicio import ServicioSesiones
from inaki.channels.android.sesiones import Sesion, SqliteSesiones
from inaki.channels.android.store import SqliteDispositivos
from inaki.kernel.domain.identity import UsuarioResuelto
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.shared.attachment import IncomingAttachment, format_album, format_attachment
from inaki.shared.identity import CANAL_USUARIO
from inaki.shared.message import Message, Role

_TIPO = {
    OutboundKind.PHOTO: "photo",
    OutboundKind.AUDIO: "audio",
    OutboundKind.VIDEO: "video",
    OutboundKind.FILE: "file",
}
"""Tipo de la gramática de attachments de cada ``OutboundKind`` de un solo fichero."""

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
        almacen: AlmacenFicheros | None = None,
        reloj: Callable[[], datetime] | None = None,
    ) -> None:
        self._sesiones = sesiones
        self._servicio = servicio
        self._hub = hub
        self._store = store
        self._gate = identity_gate
        self._agentes = agentes
        self._almacen = almacen
        self._reloj = reloj or (lambda: datetime.now(timezone.utc))

    async def entregar(
        self,
        *,
        agent_id: str,
        history: IHistoryStore,
        chat_id: str,
        text: str | None = None,
        record_history: bool,
        kind: OutboundKind = OutboundKind.TEXT,
        sources: list[Path] | None = None,
        caption: str | None = None,
    ) -> None:
        """Deja ``text`` (o la media de ``sources``) como mensaje del asistente en la sesión
        destino y avisa por SSE.

        Con ``record_history=True`` escribe también en ``history.db`` (el llamador no es
        dueño del rastro); con ``False`` solo anuncia lo que ya persistió otro. La media se
        COPIA al almacén del usuario (``file_id`` nuevos) y el mensaje lleva ``adjuntos``;
        en el historial queda con la gramática de attachments.

        Raises:
            ValueError: ``chat_id`` malformado, agente que no declara el canal, usuario
                inexistente (sin dispositivo Android) o sin permiso sobre el agente.
        """
        if agent_id not in self._agentes:
            raise ValueError(f"El agente '{agent_id}' no declara channels.android.")
        usuario_id, session_id, borrada = await self._partir(agent_id, history, chat_id)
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
        adjuntos: list[Fichero] = []
        if kind is OutboundKind.TEXT:
            cuerpo = text or ""
        else:
            adjuntos = await self._copiar(agent_id, usuario_id, sesion, sources or [])
            cuerpo = self._bloque(kind, adjuntos, caption)
        contenido = f"{NOTA_SESION_PERDIDA}\n\n{cuerpo}" if perdida else cuerpo

        mensaje = Message(role=Role.ASSISTANT, content=contenido, timestamp=self._reloj())
        id_fila: int | None
        if borrada:
            # Un ``bg-N`` a una sesión ya borrada: su turno de entrega dejó el rastro bajo el
            # scope muerto, que nadie ve. El texto queda en la Bandeja (aparece al recargar) y
            # el scope muerto se limpia. ``conversation_identity`` se conserva: de ahí sale el
            # dueño de la próxima entrega de esa sesión.
            id_fila = await history.append(
                agent_id, mensaje, channel=CANAL, chat_id=sesion.session_id
            )
            await history.clear(agent_id, CANAL, session_id)
        elif record_history:
            id_fila = await history.append(
                agent_id, mensaje, channel=CANAL, chat_id=sesion.session_id
            )
        else:
            id_fila = await buscar_id_reciente(
                history, agent_id, sesion.session_id, Role.ASSISTANT, contenido
            )
        await self._sesiones.tocar(usuario_id, sesion.session_id, self._reloj())
        referencias: dict[str, str] = {}
        if self._almacen is not None:
            if adjuntos and id_fila is not None:
                await self._almacen.ficheros.asociar([f.file_id for f in adjuntos], id_fila)
            referencias = await referencias_de_sesion(
                self._almacen.ficheros, usuario_id, sesion.session_id
            )
            referencias.update(referencias_de(adjuntos))
        await self._hub.publicar(
            usuario_id,
            "message.created",
            {
                "session_id": sesion.session_id,
                "message": mensaje_json(
                    id_fila, mensaje, [f.a_json() for f in adjuntos], referencias
                ),
            },
            True,
        )

    async def _copiar(
        self, agent_id: str, usuario_id: str, sesion: Sesion, sources: list[Path]
    ) -> list[Fichero]:
        """Copia cada fuente al almacén del usuario (``FileNotFoundError`` si falta alguna)."""
        if self._almacen is None:
            raise RuntimeError("El canal Android no tiene almacén de ficheros configurado.")
        for fuente in sources:
            if not fuente.is_file():
                raise FileNotFoundError(f"El fichero no existe: {fuente}")
        workspace = self._agentes[agent_id].agent_config.workspace.path
        return [
            await self._almacen.copiar(
                workspace=workspace,
                usuario_id=usuario_id,
                session_id=sesion.session_id,
                agent_id=agent_id,
                origen=fuente,
            )
            for fuente in sources
        ]

    @staticmethod
    def _bloque(kind: OutboundKind, ficheros: list[Fichero], caption: str | None) -> str:
        """El contenido del mensaje con la gramática de attachments (formateo en el borde)."""
        atts = [
            IncomingAttachment(
                type=tipo_de_adjunto(f.mime) if kind is OutboundKind.ALBUM else _TIPO[kind],  # type: ignore[arg-type]
                path=f.ruta,
                name=f.nombre,
                mime=f.mime,
                file_ref=f.file_id,
            )
            for f in ficheros
        ]
        if kind is OutboundKind.ALBUM:
            return format_album(atts, caption=caption)
        return format_attachment(atts[0], caption=caption)

    async def _partir(
        self, agent_id: str, history: IHistoryStore, chat_id: str
    ) -> tuple[str, str | None, bool]:
        """``(usuario, sesion | None, borrada)`` del destino; ``ValueError`` si no tiene forma.

        ``borrada`` solo vale ``True`` para una ``session_id`` pelada sin fila en ``android.db``
        cuyo dueño se recuperó de ``conversation_identity``: es el único caso en que el scope
        es de una sesión muerta y se puede limpiar sin tocar la de nadie.
        """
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
            return usuario_id, session_id, False
        # Sin barra: ``bg-N`` manda la session_id pelada; si no es una sesión de este
        # agente, es el id del usuario (Bandeja).
        sesion = await self._sesiones.obtener_por_id(destino)
        if sesion is not None and sesion.agent_id == agent_id:
            return sesion.usuario_id, sesion.session_id, False
        # Sin sesión viva: ¿era una sesión borrada? Su dueño sigue guardado en
        # ``conversation_identity`` (borrar la sesión no lo toca) y el aviso va a su Bandeja.
        identidad = await history.load_identity(agent_id, CANAL, destino)
        if identidad is not None and identidad.channel == CANAL_USUARIO:
            return identidad.chat_id, destino, sesion is None
        return destino, None, False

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
