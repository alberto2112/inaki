"""De un mensaje con media de la app a un turno: guardar, formatear con la gramática, despachar.

El canal solo recolecta lo crudo (bytes, nombre, mime) y llama a los formatters de
``inaki.shared.attachment``: nunca inventa su propio dialecto. Qué hacer con cada forma de
mensaje es lo mismo que decide Telegram:

- texto: turno normal;
- una nota de voz: se transcribe; el bloque ``@audio`` queda SIEMPRE (con o sin
  transcripción) y sin transcripción no hay turno (``depositado`` + ``aviso``);
- una foto: análisis con el slot ya tomado (``GestorTurnos.iniciar_foto``);
- varios ficheros: un ``@album`` sin análisis;
- un solo fichero: con caption corre el turno; sin caption es un depósito sin turno.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from inaki.channels.android.errores import ErrorApi
from inaki.channels.android.ficheros import AlmacenFicheros, Fichero, tipo_de_adjunto
from inaki.channels.android.ports import AgenteAlcanzable
from inaki.channels.android.sesiones import Sesion
from inaki.channels.android.subidas import Entrada, Subida
from inaki.channels.android.turnos import (
    ERROR_SESION_BORRANDOSE,
    ERROR_SESION_NO_ENCONTRADA,
    GestorTurnos,
)
from inaki.kernel.domain.identity import UsuarioResuelto
from inaki.shared.attachment import IncomingAttachment, format_album, format_attachment
from inaki.shared.errors import TranscriptionError, TranscriptionFileTooLargeError

logger = logging.getLogger(__name__)

MIME_VOZ_POR_DEFECTO = "audio/ogg"

AVISO_VOZ_DESHABILITADA = "voz_deshabilitada"
AVISO_AUDIO_GRANDE = "audio_demasiado_grande"
AVISO_TRANSCRIPCION_FALLIDA = "transcripcion_fallida"
"""Avisos estables de una voz que quedó depositada sin turno: la app decide qué mostrar."""


@dataclass
class Resultado:
    """Lo que ``POST .../messages`` le responde a la app."""

    estado: str
    adjuntos: list[dict[str, object]] = field(default_factory=list)
    aviso: str | None = None

    def a_json(self) -> dict[str, Any]:
        salida: dict[str, Any] = {"estado": self.estado}
        if self.adjuntos:
            salida["adjuntos"] = self.adjuntos
        if self.aviso:
            salida["aviso"] = self.aviso
        return salida


def _adjunto(fichero: Fichero, tipo: str | None = None) -> IncomingAttachment:
    """El attachment de la gramática de un fichero ya guardado (``file_ref`` = ``file_id``)."""
    return IncomingAttachment(
        type=tipo or tipo_de_adjunto(fichero.mime),  # type: ignore[arg-type]
        path=fichero.ruta,
        name=fichero.nombre,
        mime=fichero.mime,
        file_ref=fichero.file_id,
    )


class ServicioMedia:
    def __init__(
        self,
        *,
        agentes: Mapping[str, AgenteAlcanzable],
        almacen: AlmacenFicheros,
        turnos: GestorTurnos,
    ) -> None:
        self._agentes = agentes
        self._almacen = almacen
        self._turnos = turnos

    async def _guardar(
        self,
        usuario: UsuarioResuelto,
        sesion: Sesion,
        subida: Subida,
        guardados: list[Fichero],
    ) -> Fichero:
        agente = self._agentes[sesion.agent_id]
        fichero = await self._almacen.guardar(
            workspace=agente.agent_config.workspace.path,
            usuario_id=usuario.usuario_id,
            session_id=sesion.session_id,
            agent_id=sesion.agent_id,
            nombre=subida.nombre,
            mime=subida.mime,
            datos=subida.datos,
        )
        guardados.append(fichero)
        return fichero

    async def recibir(
        self, usuario: UsuarioResuelto, sesion: Sesion, entrada: Entrada
    ) -> Resultado:
        """Despacha un mensaje ya leído y validado (texto, ficheros o voz).

        Si el lanzamiento se rechaza porque la sesión ya no existe o se está borrando, los
        ficheros que este mensaje ya había guardado se descartan (fila y, si quedan huérfanos,
        disco): nadie los referencia y el borrado de la sesión ya pasó por delante.
        """
        guardados: list[Fichero] = []
        try:
            return await self._recibir(usuario, sesion, entrada, guardados)
        except ErrorApi as exc:
            if guardados and exc.error in (ERROR_SESION_NO_ENCONTRADA, ERROR_SESION_BORRANDOSE):
                workspace = self._agentes[sesion.agent_id].agent_config.workspace.path
                await self._almacen.descartar(workspace, guardados)
            raise

    async def _recibir(
        self,
        usuario: UsuarioResuelto,
        sesion: Sesion,
        entrada: Entrada,
        guardados: list[Fichero],
    ) -> Resultado:
        if entrada.voz is not None:
            return await self._voz(usuario, sesion, entrada.voz, entrada.texto, guardados)
        if not entrada.ficheros:
            assert entrada.texto is not None  # leer_entrada exige texto, ficheros o voz
            return Resultado(await self._turnos.iniciar(usuario, sesion, entrada.texto))

        subidos = [await self._guardar(usuario, sesion, s, guardados) for s in entrada.ficheros]
        adjuntos = [f.a_json() for f in subidos]
        atts = [_adjunto(f) for f in subidos]
        caption = entrada.texto or ""

        if len(atts) > 1:
            estado = await self._turnos.iniciar_album(
                usuario, sesion, format_album(atts, caption=caption), adjuntos
            )
            return Resultado(estado, adjuntos)

        att = atts[0]
        proceso = self._agentes[sesion.agent_id].process_photo
        if att.type == "photo" and proceso is not None:
            estado = await self._turnos.iniciar_foto(
                usuario,
                sesion,
                att=att,
                caption=caption,
                imagen=entrada.ficheros[0].datos,
                procesar=proceso,
                adjuntos=adjuntos,
            )
            return Resultado(estado, adjuntos)

        bloque = format_attachment(att, caption=caption)
        # Una foto sin ``process_photo`` es un bloque plano; un fichero sin instrucción es un
        # depósito (como Telegram: sin caption no hay turno ni gasto de tokens).
        if att.type != "photo" and not caption:
            return Resultado(
                await self._turnos.depositar(usuario, sesion, bloque, adjuntos), adjuntos
            )
        return Resultado(await self._turnos.iniciar(usuario, sesion, bloque, adjuntos), adjuntos)

    async def _voz(
        self,
        usuario: UsuarioResuelto,
        sesion: Sesion,
        voz: Subida,
        texto: str | None,
        guardados: list[Fichero],
    ) -> Resultado:
        """Pipeline de voz: guardar → ``check_size`` → transcribir → turno con ``@audio``.

        Toda salida sin transcripción deja igualmente el bloque ``@audio`` en el historial
        (persistencia simétrica): sin él el agente no tendría forma de saber qué le mandaron.
        """
        subida = Subida(voz.nombre, voz.mime or MIME_VOZ_POR_DEFECTO, voz.datos)
        fichero = await self._guardar(usuario, sesion, subida, guardados)
        adjuntos = [fichero.a_json()]
        att = _adjunto(fichero, "audio")
        marcador = format_attachment(att, caption=texto or "")

        async def depositar(aviso: str) -> Resultado:
            estado = await self._turnos.depositar(usuario, sesion, marcador, adjuntos)
            return Resultado(estado, adjuntos, aviso)

        transcribir = self._agentes[sesion.agent_id].transcribe_audio
        if transcribir is None:
            return await depositar(AVISO_VOZ_DESHABILITADA)
        try:
            transcribir.check_size(fichero.tamano)
            transcripcion = await transcribir.execute(
                voz.datos, fichero.mime, declared_size=fichero.tamano
            )
        except TranscriptionFileTooLargeError as exc:
            logger.warning(
                "Android: audio demasiado grande para '%s': %d bytes > límite %d bytes",
                sesion.agent_id,
                exc.size_bytes,
                exc.limit_bytes,
            )
            return await depositar(AVISO_AUDIO_GRANDE)
        except TranscriptionError as exc:
            # Cubre también la transcripción vacía. Solo la clase al log: el texto del
            # provider puede traer datos que no son del cliente.
            logger.warning(
                "Android: transcripción fallida para '%s' (%s)", sesion.agent_id, type(exc).__name__
            )
            return await depositar(AVISO_TRANSCRIPCION_FALLIDA)

        bloque = format_attachment(att, transcription=transcripcion, caption=texto or "")
        return Resultado(await self._turnos.iniciar(usuario, sesion, bloque, adjuntos), adjuntos)
