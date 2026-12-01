"""La compuerta de identidad de Telegram: quién habla, ANTES de persistir nada.

Es la única pieza del canal que decide si un update entra y con qué identidad. Corre
primero en los handlers de mensaje (texto, voz, foto, álbum, ficheros) y en ``/start``:
un no vinculado no deja filas en ``history.db``, no se transcribe, no se descarga ni
dispara un turno.

- **Privado**: ``gate.resolver``. Vinculado y con el agente permitido → ``Admision`` con
  identidad ``("user", id)`` y ``es_operador = rol == operador``. Vinculado sin el agente →
  una línea fija. No vinculado → silencio si está bloqueado; si el texto tiene forma de
  token, canje; si no, "No te conozco".
- **Grupo**: ``allowed_chat_ids`` decide si el bot habla ahí. La identidad es la del grupo,
  nunca hay operador y un token pegado no canjea (quedaría a la vista de todos).

El canal solo traduce su I/O: la lógica de identidad vive detrás de ``IIdentityGate`` (kernel).
El texto de un token NUNCA se loguea.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass

from telegram import Update

from inaki.channels.telegram.auth import TelegramAuth
from inaki.channels.telegram.message_mapper import _TIPOS_GRUPO
from inaki.kernel.domain.identity import Rol
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.shared.errors import CanjesAgotadosError, TokenInvalidoError
from inaki.shared.identity import CANAL_USUARIO, IdentityScope, parece_token

logger = logging.getLogger(__name__)

CANAL = "telegram"

MENSAJE_NO_CONOZCO = "No te conozco. Mandame tu token de registro."
MENSAJE_TOKEN_INVALIDO = "Token inválido o vencido."
MENSAJE_AGENTE_NO_HABILITADO = "Este agente no está habilitado para tu usuario."


@dataclass(frozen=True)
class Admision:
    """Veredicto de la compuerta para un update admitido."""

    identidad: IdentityScope
    """Con quién se etiqueta el turno: ``("user", id)`` en privado, el grupo en un grupo."""
    es_operador: bool
    """Privado ∧ vinculado ∧ rol operador. En un grupo, siempre ``False``."""


# Álbumes ya respondidos con un rechazo: acotado, los álbumes son efímeros.
_ALBUMES_RESPONDIDOS_MAX = 256


class CompuertaTelegram:
    def __init__(self, *, gate: IIdentityGate, auth: TelegramAuth, agent_id: str) -> None:
        self._gate = gate
        self._auth = auth
        self._agent_id = agent_id
        # Un álbum llega como N updates con el mismo ``media_group_id``: el rechazo se
        # responde UNA vez por álbum, no una por foto (spam y límite de envíos por chat).
        self._albumes_respondidos: OrderedDict[str, None] = OrderedDict()

    async def admitir(self, update: Update) -> Admision | None:
        """``Admision`` si el update puede seguir; ``None`` si la compuerta lo resolvió."""
        chat = update.effective_chat
        user = update.effective_user
        if chat is None or user is None:
            return None
        if chat.type in _TIPOS_GRUPO:
            if not self._auth.is_allowed_chat(chat.id):
                logger.warning("Mensaje rechazado de chat_id=%s (grupo no permitido)", chat.id)
                return None
            return Admision(identidad=IdentityScope(CANAL, str(chat.id)), es_operador=False)

        usuario = await self._gate.resolver(CANAL, str(user.id))
        if usuario is not None:
            if not usuario.permite(self._agent_id):
                await self._rechazar(update, MENSAJE_AGENTE_NO_HABILITADO)
                return None
            return Admision(
                identidad=IdentityScope(CANAL_USUARIO, usuario.usuario_id),
                es_operador=usuario.rol == Rol.OPERADOR,
            )

        if await self._gate.esta_bloqueado(CANAL, str(user.id)):
            return None
        message = update.message
        # Solo el texto plano puede ser un token: el caption de un media no canjea.
        texto = message.text if message is not None else None
        if isinstance(texto, str) and parece_token(texto):
            await self.canjear_desde(update, texto)
        else:
            await self._rechazar(update, MENSAJE_NO_CONOZCO)
        return None

    async def canjear_desde(self, update: Update, texto: str) -> None:
        """Canjea ``texto`` como token de registro del remitente (solo en privado).

        Lo comparten el texto plano y ``/start <token>``. En un grupo no hace nada.
        """
        chat = update.effective_chat
        user = update.effective_user
        message = update.message
        if chat is None or user is None or chat.type in _TIPOS_GRUPO:
            return
        if await self._gate.esta_bloqueado(CANAL, str(user.id)):
            return
        try:
            usuario = await self._gate.canjear(
                texto, CANAL, str(user.id), self._etiqueta(update), agent_id=self._agent_id
            )
        except CanjesAgotadosError:
            return
        except TokenInvalidoError:
            await self._responder(update, MENSAJE_TOKEN_INVALIDO)
            return
        if message is not None:
            try:
                await message.delete()
            except Exception:
                logger.warning("No se pudo borrar el mensaje con el token del chat_id=%s", chat.id)
        await self._responder(update, f"Hola, {usuario.nombre}")

    async def _rechazar(self, update: Update, texto: str) -> None:
        """Responde un rechazo, una sola vez por álbum."""
        message = update.message
        album = getattr(message, "media_group_id", None) if message is not None else None
        if isinstance(album, str):
            if album in self._albumes_respondidos:
                return
            self._albumes_respondidos[album] = None
            if len(self._albumes_respondidos) > _ALBUMES_RESPONDIDOS_MAX:
                self._albumes_respondidos.popitem(last=False)
        await self._responder(update, texto)

    @staticmethod
    def _etiqueta(update: Update) -> str:
        user = update.effective_user
        assert user is not None
        username = getattr(user, "username", None)
        if username:
            return f"@{username}"
        return str(getattr(user, "first_name", None) or user.id)

    @staticmethod
    async def _responder(update: Update, texto: str) -> None:
        # ``send_message`` y no ``reply_text``: tras borrar el mensaje del token no hay a quién citar.
        chat = update.effective_chat
        if chat is not None:
            await chat.send_message(texto)
