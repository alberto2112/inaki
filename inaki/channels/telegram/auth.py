"""Autorización de CHATS del bot de Telegram: desde qué grupos puede hablar.

Objeto puro (sin PTB, sin I/O). Quién es el remitente de un mensaje (identidad y
privilegio de operador) ya NO se decide acá: lo decide ``CompuertaTelegram``
(``compuerta.py``) con el ``IIdentityGate`` del kernel. Esta clase solo conserva
``allowed_chat_ids`` (``is_allowed_chat``), que consultan la compuerta y el ingress de
broadcast (que llega sin ``Update``).
"""

from __future__ import annotations


class TelegramAuth:
    """Autorización de chats: en un grupo, el ``chat_id`` debe estar en ``allowed_chat_ids``
    (lista vacía = el bot NO responde en grupos). Quién habla lo decide la compuerta de
    identidad, no esta clase."""

    def __init__(self, allowed_chat_ids: tuple[str, ...]) -> None:
        self.allowed_chat_ids: list[str] = list(allowed_chat_ids)

    def is_allowed_chat(self, chat_id: int | str) -> bool:
        """Solo grupos: ``allowed_chat_ids`` es la única fuente de "dónde vive el bot"."""
        return str(chat_id) in self.allowed_chat_ids
