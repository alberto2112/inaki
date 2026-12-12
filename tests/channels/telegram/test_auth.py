"""``TelegramAuth``: la autorización de CHATS, aislada del bot.

Quién es el remitente (identidad, operador) lo decide ``TelegramGate``
(``test_gate.py``) y quién puede cada slash, ``test_slash_gate.py``. Lo que queda acá es
``allowed_chat_ids``.
"""

from __future__ import annotations

import inspect

from inaki.channels.telegram.auth import TelegramAuth


def test_group_empty_list_does_not_respond() -> None:
    assert not TelegramAuth(()).is_allowed_chat(-100)


def test_group_in_list_responds_with_int_or_str() -> None:
    auth = TelegramAuth(("-100",))
    assert auth.is_allowed_chat(-100) and auth.is_allowed_chat("-100")
    assert not auth.is_allowed_chat(-200)


def test_auth_does_not_decide_identity_or_privilege() -> None:
    """Ni ``is_allowed`` / ``is_operator`` / ``is_authorized``: ningún handler (mensaje, slash,
    aviso online) los consulta; el veredicto sale de ``IIdentityGate``."""
    for name in ("is_allowed", "is_operator", "is_authorized", "operadores"):
        assert not hasattr(TelegramAuth, name), name

    from inaki.channels.telegram import bot, commands, media, turn

    for modulo in (bot, commands, media, turn):
        source = inspect.getsource(modulo)
        for name in ("auth.is_allowed(", "auth.is_operator(", "auth.is_authorized("):
            assert name not in source, (modulo.__name__, name)
