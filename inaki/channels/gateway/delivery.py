"""Entrega proactiva: lo que el agente dice por su cuenta (recordatorios, ``bg-N``, ``channel_send``).

Es el lado "dónde cae" del outbound del gateway. El ``chat_id`` que llega es:

- ``"<usuario>/<sesion>"``: esa sesión (un recordatorio agendado desde ella);
- ``"<usuario>"``: la Bandeja del agente para ese usuario;
- ``"<sesion>"`` pelada: lo que manda la cola de ``bg-N`` (``task.chat_id`` es la sesión).

Una sesión borrada, ajena o de otro agente NO se pierde ni se filtra: el aviso cae en la
Bandeja con una nota que dice por qué.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.files import FileStore, File, attachment_type
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.messages import (
    announce_taken,
    find_recent_id,
    message_json,
    references_of,
    session_references,
)
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.service import SessionService, announce_session
from inaki.channels.gateway.sessions import Session, SqliteSessions
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.domain.identity import ResolvedUser
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.shared.attachment import IncomingAttachment, format_album, format_attachment
from inaki.shared.identity import USER_CHANNEL
from inaki.shared.message import Message, Role

_KIND = {
    OutboundKind.PHOTO: "photo",
    OutboundKind.AUDIO: "audio",
    OutboundKind.VOICE: "audio",
    OutboundKind.VIDEO: "video",
    OutboundKind.FILE: "file",
}
"""Tipo de la gramática de attachments de cada ``OutboundKind`` de un solo fichero."""

LOST_SESSION_NOTE = "(La sesión a la que iba este aviso ya no existe: te lo dejo en la Bandeja.)"


class ProactiveDelivery:
    def __init__(
        self,
        *,
        sessions: SqliteSessions,
        service: SessionService,
        hub: EventHub,
        store: SqliteDevices,
        identity_gate: IIdentityGate,
        agents: Mapping[str, ReachableAgent],
        file_store: FileStore | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._sessions = sessions
        self._service = service
        self._hub = hub
        self._store = store
        self._gate = identity_gate
        self._agents = agents
        self._file_store = file_store
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def deliver(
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
        dueño del rastro); con ``False`` solo anuncia el texto que ya persistió otro. La media
        se COPIA al almacén del usuario (``file_id`` nuevos), el mensaje lleva ``adjuntos`` y
        se escribe SIEMPRE en el historial, con la gramática de attachments: es la entrega
        misma, no un rastro, y nadie más pudo persistirla.

        Raises:
            ValueError: ``chat_id`` malformado, agente sin el canal activo, usuario
                inexistente (sin dispositivo) o sin permiso sobre el agente.
        """
        user_id, session_id, session, deleted = await self._destination(agent_id, history, chat_id)
        lost = session_id is not None and (session.session_id != session_id)
        attachments: list[File] = []
        if kind is OutboundKind.TEXT:
            body = text or ""
        else:
            attachments = await self._copy(agent_id, user_id, session, sources or [])
            body = self._block(kind, attachments, caption)
        content = f"{LOST_SESSION_NOTE}\n\n{body}" if lost else body

        message = Message(role=Role.ASSISTANT, content=content, timestamp=self._clock())
        row_id: int | None
        if deleted:
            # Un ``bg-N`` a una sesión ya borrada: su turno de entrega dejó el rastro bajo el
            # scope muerto, que nadie ve. El texto queda en la Bandeja (aparece al recargar) y
            # el scope muerto se limpia. ``conversation_identity`` se conserva: de ahí sale el
            # dueño de la próxima entrega de esa sesión.
            row_id = await history.append(
                agent_id, message, channel=CHANNEL, chat_id=session.session_id
            )
            await history.clear(agent_id, CHANNEL, session_id)
        elif record_history or attachments:
            # La media se escribe siempre: en el gateway la fila ES la entrega (la app lee la
            # sesión de ``history.db``), no un rastro de ella. Nadie más pudo persistirla (sus
            # ``file_id`` acaban de nacer): con ``record_history=False`` llegaría por SSE y se
            # esfumaría al recargar. El rastro del tool loop (tool call + result) sigue siendo
            # suyo: el loader reubica esta fila tras el grupo (``outbound-send-single-owner``).
            row_id = await history.append(
                agent_id, message, channel=CHANNEL, chat_id=session.session_id
            )
        else:
            row_id = await find_recent_id(
                history, agent_id, session.session_id, Role.ASSISTANT, content
            )
        await self._sessions.touch(user_id, session.session_id, self._clock())
        references: dict[str, str] = {}
        if self._file_store is not None:
            if attachments and row_id is not None:
                await self._file_store.files.associate([f.file_id for f in attachments], row_id)
            references = await session_references(
                self._file_store.files, user_id, session.session_id
            )
            references.update(references_of(attachments))
        await self._hub.publish(
            user_id,
            "message.created",
            {
                "session_id": session.session_id,
                "message": message_json(
                    row_id, message, [f.a_json() for f in attachments], references
                ),
            },
            True,
        )
        await announce_session(self._sessions, self._hub, user_id, session.session_id)

    async def deliver_secret(
        self, *, agent_id: str, history: IHistoryStore, chat_id: str, text: str
    ) -> None:
        """Muestra ``text`` (un token de registro) en los dispositivos conectados, sin guardarlo.

        Va como ``secret.notice``, transitorio: ni ``history.db`` ni ``eventos`` lo ven, así
        que nadie lo recupera después. Por eso exige un dispositivo conectado AHORA, y una
        sesión muerta falla en vez de caer en la Bandeja.

        Raises:
            ValueError: los destinos inválidos de :meth:`deliver`, o la sesión ya no existe.
            RuntimeError: el usuario no tiene ningún dispositivo conectado.
        """
        user_id, session_id, session, _deleted = await self._destination(agent_id, history, chat_id)
        if session_id is not None and session.session_id != session_id:
            raise ValueError("La sesión que pidió el secreto ya no existe.")
        if not self._hub.connected_devices(user_id):
            raise RuntimeError("El usuario no tiene ningún dispositivo conectado.")
        await self._hub.publish(
            user_id, "secret.notice", {"session_id": session.session_id, "text": text}, False
        )

    async def announce_taken(
        self, *, agent_id: str, history: IHistoryStore, chat_id: str, messages: Sequence[Message]
    ) -> None:
        """``messages.taken`` en la sesión de ``chat_id``: el turno que entrega ahí los leyó."""
        user_id, _requested, session, _deleted = await self._destination(agent_id, history, chat_id)
        await announce_taken(self._hub, user_id, session.session_id, messages)

    async def _copy(
        self, agent_id: str, user_id: str, session: Session, sources: list[Path]
    ) -> list[File]:
        """Copia cada fuente al almacén del usuario (``FileNotFoundError`` si falta alguna)."""
        if self._file_store is None:
            raise RuntimeError("El canal gateway no tiene almacén de ficheros configurado.")
        for source in sources:
            if not source.is_file():
                raise FileNotFoundError(f"El fichero no existe: {source}")
        workspace = self._agents[agent_id].agent_config.workspace.path
        return [
            await self._file_store.copy(
                workspace=workspace,
                user_id=user_id,
                session_id=session.session_id,
                agent_id=agent_id,
                source=source,
            )
            for source in sources
        ]

    @staticmethod
    def _block(kind: OutboundKind, files: list[File], caption: str | None) -> str:
        """El contenido del mensaje con la gramática de attachments (formateo en el borde)."""
        atts = [
            IncomingAttachment(
                type=attachment_type(f.mime) if kind is OutboundKind.ALBUM else _KIND[kind],  # type: ignore[arg-type]
                path=f.path,
                name=f.name,
                mime=f.mime,
                file_ref=f.file_id,
            )
            for f in files
        ]
        if kind is OutboundKind.ALBUM:
            return format_album(atts, caption=caption)
        return format_attachment(atts[0], caption=caption)

    async def history_chat_id(self, *, agent_id: str, history: IHistoryStore, chat_id: str) -> str:
        """La ``session_id`` donde caería una entrega a ``chat_id``: el scope de historial
        en el que un turno dirigido a ese destino debe persistir.

        Resuelve el destino igual que :meth:`deliver` (incluida la Bandeja, que se crea si
        falta), así el envío posterior con ``record_history=False`` encuentra la fila.

        Raises:
            ValueError: los mismos destinos inválidos que :meth:`deliver`.
        """
        _user_id, _requested, session, _deleted = await self._destination(
            agent_id, history, chat_id
        )
        return session.session_id

    async def _destination(
        self, agent_id: str, history: IHistoryStore, chat_id: str
    ) -> tuple[str, str | None, Session, bool]:
        """``(usuario, sesion_pedida | None, sesion_destino, borrada)`` de ``chat_id``.

        La única resolución del destino: la usan :meth:`deliver` y :meth:`history_chat_id`.

        Raises:
            ValueError: agente sin el canal, ``chat_id`` malformado, usuario inexistente
                (sin dispositivo) o sin permiso sobre el agente.
        """
        if agent_id not in self._agents:
            raise ValueError(
                f"El agente '{agent_id}' no tiene activo channels.gateway (enabled: true)."
            )
        user_id, session_id, deleted = await self._split(agent_id, history, chat_id)
        user = await self._find_user(user_id)
        if user is None:
            raise ValueError(
                f"El usuario '{user_id}' no existe o no tiene un dispositivo vinculado."
            )
        if not user.allows(agent_id):
            raise ValueError(f"El usuario '{user_id}' no tiene permitido el agente '{agent_id}'.")
        session = await self._target_session(user_id, agent_id, session_id)
        return user_id, session_id, session, deleted

    async def _split(
        self, agent_id: str, history: IHistoryStore, chat_id: str
    ) -> tuple[str, str | None, bool]:
        """``(usuario, sesion | None, borrada)`` del destino; ``ValueError`` si no tiene forma.

        ``borrada`` solo vale ``True`` para una ``session_id`` pelada sin fila en ``gateway.db``
        cuyo dueño se recuperó de ``conversation_identity``: es el único caso en que el scope
        es de una sesión muerta y se puede limpiar sin tocar la de nadie.
        """
        target = chat_id.strip()
        if not target:
            raise ValueError("El Destino del gateway no puede ser vacío.")
        if "/" in target:
            user_id, _, session_id = target.partition("/")
            if not user_id.strip() or not session_id.strip() or "/" in session_id:
                raise ValueError(
                    f"Destino del gateway inválido: '{target}'. "
                    "Usá '<usuario>' o '<usuario>/<sesion>'."
                )
            return user_id, session_id, False
        # Sin barra: ``bg-N`` manda la session_id pelada; si no es una sesión de este
        # agente, es el id del usuario (Bandeja).
        session = await self._sessions.get_by_id(target)
        if session is not None and session.agent_id == agent_id:
            return session.user_id, session.session_id, False
        # Sin sesión viva: ¿era una sesión borrada? Su dueño sigue guardado en
        # ``conversation_identity`` (borrar la sesión no lo toca) y el aviso va a su Bandeja.
        identity = await history.load_identity(agent_id, CHANNEL, target)
        if identity is not None and identity.channel == USER_CHANNEL:
            return identity.chat_id, target, session is None
        return target, None, False

    async def _target_session(self, user_id: str, agent_id: str, session_id: str | None) -> Session:
        if session_id is not None:
            session = await self._sessions.get(user_id, session_id)
            if session is not None and session.agent_id == agent_id:
                return session
        return await self._service.inbox(user_id, agent_id)

    async def _find_user(self, user_id: str) -> ResolvedUser | None:
        """La compuerta resuelve puertas, no usuarios: se recorren las del canal."""
        for device_id in await self._store.list_ids():
            user = await self._gate.resolver(CHANNEL, device_id)
            if user is not None and user.user_id == user_id:
                return user
        return None
