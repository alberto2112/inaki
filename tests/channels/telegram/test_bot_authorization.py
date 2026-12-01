"""Tests de la matriz de autorización del TelegramBot.

Cubre la regla de auth granular:

- Grupo: SOLO ``allowed_chat_ids`` filtra por chat (``TelegramAuth.is_allowed_chat``).
- ``allowed_chat_ids`` vacío = el bot NO responde en grupos (solo privados).

Quién habla en privado lo decide la compuerta de identidad (``test_compuerta.py``).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from inaki.channels.telegram.ports import TelegramChannelSettings

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_bot(*, allowed_chat_ids: list[int]):
    cfg = MagicMock()
    cfg.id = "inaki"
    cfg.name = "Inaki"
    cfg.description = "Asistente"
    # El builder del container normaliza los ids a str antes de armar el VO.
    cfg.telegram = TelegramChannelSettings(
        token="dummy-token",
        allowed_chat_ids=tuple(str(cid) for cid in allowed_chat_ids),
        reactions=False,
    )
    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app
        from inaki.channels.telegram.bot import TelegramBot

        return TelegramBot(settings=cfg, ports=MagicMock())


def _private_update(*, user_id: int) -> MagicMock:
    update = MagicMock()
    update.effective_chat.type = "private"
    update.effective_chat.id = user_id
    update.effective_user.id = user_id
    return update


def _group_update(*, chat_id: int, user_id: int) -> MagicMock:
    update = MagicMock()
    update.effective_chat.type = "supergroup"
    update.effective_chat.id = chat_id
    update.effective_user.id = user_id
    return update


# ---------------------------------------------------------------------------
# _is_allowed_chat — nueva semántica del vacío
# ---------------------------------------------------------------------------


def test_is_allowed_chat_vacio_rechaza():
    """SCN-2.1: lista vacía => ningún grupo autorizado (cambio de comportamiento)."""
    bot = _build_bot(allowed_chat_ids=[])
    assert bot._auth.is_allowed_chat(-100123) is False


def test_is_allowed_chat_en_lista_acepta():
    bot = _build_bot(allowed_chat_ids=[-100123])
    assert bot._auth.is_allowed_chat(-100123) is True
    assert bot._auth.is_allowed_chat(-100999) is False
