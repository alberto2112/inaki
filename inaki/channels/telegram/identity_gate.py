"""La compuerta de identidad de Telegram: quién habla, ANTES de persistir nada.

Es la única pieza del canal que decide si un update entra y con qué identidad. Corre
primero en los handlers de mensaje (texto, voz, foto, álbum, ficheros) y en ``/start``:
un no vinculado no deja filas en ``history.db``, no se transcribe, no se descarga ni
dispara un turno.

- **Privado**: ``gate.resolver``. Vinculado y con el agente permitido → ``Admission`` con
  identidad ``("user", id)`` y ``is_operator = role == operator``. Vinculado sin el agente →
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
from inaki.channels.telegram.message_mapper import _GROUP_TYPES
from inaki.kernel.domain.identity import UserRole
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.shared.errors import RedemptionsExhaustedError, InvalidTokenError
from inaki.shared.identity import USER_CHANNEL, IdentityScope, looks_like_token

logger = logging.getLogger(__name__)

CHANNEL = "telegram"

MESSAGE_DONT_KNOW_YOU = "No te conozco. Mandame tu token de registro."
MESSAGE_INVALID_TOKEN = "Token inválido o vencido."
MESSAGE_AGENT_NOT_ENABLED = "Este agente no está habilitado para tu usuario."


@dataclass(frozen=True)
class Admission:
    """Veredicto de la compuerta para un update admitido."""

    identity: IdentityScope
    """Con quién se etiqueta el turno: ``("user", id)`` en privado, el grupo en un grupo."""
    is_operator: bool
    """Privado ∧ vinculado ∧ rol operador. En un grupo, siempre ``False``."""


# Álbumes ya respondidos con un rechazo: acotado, los álbumes son efímeros.
_ANSWERED_ALBUMS_MAX = 256


class TelegramGate:
    def __init__(self, *, gate: IIdentityGate, auth: TelegramAuth, agent_id: str) -> None:
        self._gate = gate
        self._auth = auth
        self._agent_id = agent_id
        # Un álbum llega como N updates con el mismo ``media_group_id``: el rechazo se
        # responde UNA vez por álbum, no una por foto (spam y límite de envíos por chat).
        self._answered_albums: OrderedDict[str, None] = OrderedDict()

    async def admit(self, update: Update) -> Admission | None:
        """``Admission`` si el update puede seguir; ``None`` si la compuerta lo resolvió."""
        chat = update.effective_chat
        user = update.effective_user
        if chat is None or user is None:
            return None
        if chat.type in _GROUP_TYPES:
            if not self._auth.is_allowed_chat(chat.id):
                logger.warning("Mensaje rechazado de chat_id=%s (grupo no permitido)", chat.id)
                return None
            return Admission(identity=IdentityScope(CHANNEL, str(chat.id)), is_operator=False)

        linked_user = await self._gate.resolver(CHANNEL, str(user.id))
        if linked_user is not None:
            if not linked_user.allows(self._agent_id):
                await self._reject(update, MESSAGE_AGENT_NOT_ENABLED)
                return None
            return Admission(
                identity=IdentityScope(USER_CHANNEL, linked_user.user_id),
                is_operator=linked_user.role == UserRole.OPERATOR,
            )

        if await self._gate.is_blocked(CHANNEL, str(user.id)):
            return None
        message = update.message
        # Solo el texto plano puede ser un token: el caption de un media no canjea.
        text = message.text if message is not None else None
        if isinstance(text, str) and looks_like_token(text):
            await self.redeem_from(update, text)
        else:
            await self._reject(update, MESSAGE_DONT_KNOW_YOU)
        return None

    async def redeem_from(self, update: Update, text: str) -> None:
        """Canjea ``texto`` como token de registro del remitente (solo en privado).

        Lo comparten el texto plano y ``/start <token>``. En un grupo no hace nada.
        """
        chat = update.effective_chat
        user = update.effective_user
        message = update.message
        if chat is None or user is None or chat.type in _GROUP_TYPES:
            return
        if await self._gate.is_blocked(CHANNEL, str(user.id)):
            return
        try:
            linked_user = await self._gate.redeem(
                text, CHANNEL, str(user.id), self._label(update), agent_id=self._agent_id
            )
        except RedemptionsExhaustedError:
            return
        except InvalidTokenError:
            await self._responder(update, MESSAGE_INVALID_TOKEN)
            return
        if message is not None:
            try:
                await message.delete()
            except Exception:
                logger.warning("No se pudo borrar el mensaje con el token del chat_id=%s", chat.id)
        await self._responder(update, f"Hola, {linked_user.name}")

    async def _reject(self, update: Update, text: str) -> None:
        """Responde un rechazo, una sola vez por álbum."""
        message = update.message
        album = getattr(message, "media_group_id", None) if message is not None else None
        if isinstance(album, str):
            if album in self._answered_albums:
                return
            self._answered_albums[album] = None
            if len(self._answered_albums) > _ANSWERED_ALBUMS_MAX:
                self._answered_albums.popitem(last=False)
        await self._responder(update, text)

    @staticmethod
    def _label(update: Update) -> str:
        user = update.effective_user
        assert user is not None
        username = getattr(user, "username", None)
        if username:
            return f"@{username}"
        return str(getattr(user, "first_name", None) or user.id)

    @staticmethod
    async def _responder(update: Update, text: str) -> None:
        # ``send_message`` y no ``reply_text``: tras borrar el mensaje del token no hay a quién citar.
        chat = update.effective_chat
        if chat is not None:
            await chat.send_message(text)
