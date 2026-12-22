"""De un mensaje con media de la app a un turno: guardar, formatear con la gramática, despachar.

El canal solo recolecta lo crudo (bytes, nombre, mime) y llama a los formatters de
``inaki.shared.attachment``: nunca inventa su propio dialecto. Qué hacer con cada forma de
mensaje es lo mismo que decide Telegram:

- texto: turno normal;
- una nota de voz: se transcribe; el bloque ``@audio`` queda SIEMPRE (con o sin
  transcripción) y sin transcripción no hay turno (``depositado`` + ``aviso``);
- una foto: análisis con el slot ya tomado (``TurnManager.start_photo``);
- varios ficheros: un ``@album`` sin análisis;
- un solo fichero: con caption corre el turno; sin caption es un depósito sin turno.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from inaki.channels.gateway.commands import SlashCommands, parse
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import FileStore, File, attachment_type
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.sessions import Session
from inaki.channels.gateway.uploads import Input, Upload
from inaki.channels.gateway.turns import (
    ERROR_SESSION_BEING_DELETED,
    ERROR_SESSION_NOT_FOUND,
    Receipt,
    TurnManager,
)
from inaki.kernel.domain.identity import ResolvedUser
from inaki.shared.attachment import IncomingAttachment, format_album, format_attachment
from inaki.shared.errors import TranscriptionError, TranscriptionFileTooLargeError

logger = logging.getLogger(__name__)

DEFAULT_VOICE_MIME = "audio/ogg"

VOICE_DISABLED_WARNING = "voz_deshabilitada"
LARGE_AUDIO_WARNING = "audio_demasiado_grande"
TRANSCRIPTION_FAILED_WARNING = "transcripcion_fallida"
"""Avisos estables de una voz que quedó depositada sin turno: la app decide qué mostrar."""


@dataclass
class Result:
    """Lo que ``POST .../messages`` le responde a la app."""

    receipt: Receipt
    attachments: list[dict[str, object]] = field(default_factory=list)
    warning: str | None = None

    def a_json(self) -> dict[str, Any]:
        output: dict[str, Any] = {"estado": self.receipt.status}
        if self.attachments:
            output["adjuntos"] = self.attachments
        if self.warning:
            output["aviso"] = self.warning
        return output


def _attachment(file: File, kind: str | None = None) -> IncomingAttachment:
    """El attachment de la gramática de un fichero ya guardado (``file_ref`` = ``file_id``)."""
    return IncomingAttachment(
        type=kind or attachment_type(file.mime),  # type: ignore[arg-type]
        path=file.path,
        name=file.name,
        mime=file.mime,
        file_ref=file.file_id,
    )


class MediaService:
    def __init__(
        self,
        *,
        agents: Mapping[str, ReachableAgent],
        file_store: FileStore,
        turns: TurnManager,
        commands: SlashCommands | None = None,
    ) -> None:
        """``commands``: los slashes del gateway; un texto puro que empieza por uno no es un
        turno (``None`` = todo texto va al LLM)."""
        self._agents = agents
        self._file_store = file_store
        self._turns = turns
        self._commands = commands

    async def _save(
        self,
        user: ResolvedUser,
        session: Session,
        upload: Upload,
        saved: list[File],
        *,
        voice: bool = False,
    ) -> File:
        agent = self._agents[session.agent_id]
        file = await self._file_store.save(
            workspace=agent.agent_config.workspace.path,
            user_id=user.user_id,
            session_id=session.session_id,
            agent_id=session.agent_id,
            name=upload.name,
            mime=upload.mime,
            data=upload.data,
            voice=voice,
        )
        saved.append(file)
        return file

    async def receive(self, user: ResolvedUser, session: Session, entry: Input) -> Result:
        """Despacha un mensaje ya leído y validado (texto, ficheros o voz).

        Si el lanzamiento se rechaza porque la sesión ya no existe o se está borrando, los
        ficheros que este mensaje ya había guardado se descartan (fila y, si quedan huérfanos,
        disco): nadie los referencia y el borrado de la sesión ya pasó por delante.
        """
        saved: list[File] = []
        try:
            return await self._receive(user, session, entry, saved)
        except ErrorApi as exc:
            if saved and exc.error in (ERROR_SESSION_NOT_FOUND, ERROR_SESSION_BEING_DELETED):
                workspace = self._agents[session.agent_id].agent_config.workspace.path
                await self._file_store.discard(workspace, saved)
            raise

    async def _receive(
        self,
        user: ResolvedUser,
        session: Session,
        entry: Input,
        saved: list[File],
    ) -> Result:
        cmid = entry.client_message_id
        if entry.voice is not None:
            return await self._voice(user, session, entry.voice, entry.text, cmid, saved)
        if not entry.files:
            assert entry.text is not None  # leer_entrada exige texto, ficheros o voz
            command = parse(entry.text) if self._commands is not None else None
            if command is not None and self._commands is not None:
                commands = self._commands
                return Result(
                    await self._turns.command(
                        user,
                        session,
                        entry.text,
                        lambda: commands.run(user, session, command),
                        client_message_id=cmid,
                    )
                )
            return Result(
                await self._turns.start(user, session, entry.text, client_message_id=cmid)
            )

        uploaded = [await self._save(user, session, s, saved) for s in entry.files]
        attachments = [f.a_json() for f in uploaded]
        atts = [_attachment(f) for f in uploaded]
        caption = entry.text or ""

        if len(atts) > 1:
            receipt = await self._turns.start_album(
                user,
                session,
                format_album(atts, caption=caption),
                attachments,
                client_message_id=cmid,
            )
            return Result(receipt, attachments)

        att = atts[0]
        process = self._agents[session.agent_id].process_photo
        if att.type == "photo" and process is not None:
            receipt = await self._turns.start_photo(
                user,
                session,
                att=att,
                caption=caption,
                image=entry.files[0].data,
                process=process,
                attachments=attachments,
                client_message_id=cmid,
            )
            return Result(receipt, attachments)

        block = format_attachment(att, caption=caption)
        # Una foto sin ``process_photo`` es un bloque plano; un fichero sin instrucción es un
        # depósito (como Telegram: sin caption no hay turno ni gasto de tokens).
        if att.type != "photo" and not caption:
            receipt = await self._turns.deposit(
                user, session, block, attachments, client_message_id=cmid
            )
        else:
            receipt = await self._turns.start(
                user, session, block, attachments, client_message_id=cmid
            )
        return Result(receipt, attachments)

    async def _voice(
        self,
        user: ResolvedUser,
        session: Session,
        voice: Upload,
        text: str | None,
        client_message_id: str | None,
        saved: list[File],
    ) -> Result:
        """Pipeline de voz: guardar → ``check_size`` → transcribir → turno con ``@audio``.

        Toda salida sin transcripción deja igualmente el bloque ``@audio`` en el historial
        (persistencia simétrica): sin él el agente no tendría forma de saber qué le mandaron.
        """
        upload = Upload(voice.name, voice.mime or DEFAULT_VOICE_MIME, voice.data)
        file = await self._save(user, session, upload, saved, voice=True)
        attachments = [file.a_json()]
        att = _attachment(file, "audio")
        marker = format_attachment(att, caption=text or "")

        async def deposit(warning: str) -> Result:
            receipt = await self._turns.deposit(
                user, session, marker, attachments, client_message_id=client_message_id
            )
            return Result(receipt, attachments, warning)

        transcribe = self._agents[session.agent_id].transcribe_audio
        if transcribe is None:
            return await deposit(VOICE_DISABLED_WARNING)
        try:
            transcribe.check_size(file.size)
            transcription = await transcribe.execute(voice.data, file.mime, declared_size=file.size)
        except TranscriptionFileTooLargeError as exc:
            logger.warning(
                "Gateway: audio demasiado grande para '%s': %d bytes > límite %d bytes",
                session.agent_id,
                exc.size_bytes,
                exc.limit_bytes,
            )
            return await deposit(LARGE_AUDIO_WARNING)
        except TranscriptionError as exc:
            # Cubre también la transcripción vacía. Solo la clase al log: el texto del
            # provider puede traer datos que no son del cliente.
            logger.warning(
                "Gateway: transcripción fallida para '%s' (%s)",
                session.agent_id,
                type(exc).__name__,
            )
            return await deposit(TRANSCRIPTION_FAILED_WARNING)

        block = format_attachment(att, transcription=transcription, caption=text or "")
        receipt = await self._turns.start(
            user, session, block, attachments, client_message_id=client_message_id
        )
        return Result(receipt, attachments)
