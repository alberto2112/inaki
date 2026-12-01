"""``TelegramAuth``: la autorización de CHATS, aislada del bot.

Quién es el remitente (identidad, operador) lo decide ``CompuertaTelegram``
(``test_compuerta.py``) y quién puede cada slash, ``test_slash_gate.py``. Lo que queda acá es
``allowed_chat_ids``.
"""

from __future__ import annotations

import inspect

from inaki.channels.telegram.auth import TelegramAuth


def test_grupo_lista_vacia_no_responde() -> None:
    assert not TelegramAuth(()).is_allowed_chat(-100)


def test_grupo_en_lista_responde_con_int_o_str() -> None:
    auth = TelegramAuth(("-100",))
    assert auth.is_allowed_chat(-100) and auth.is_allowed_chat("-100")
    assert not auth.is_allowed_chat(-200)


def test_auth_no_decide_identidad_ni_privilegio() -> None:
    """Ni ``is_allowed`` / ``is_operator`` / ``is_authorized``: ningún handler (mensaje, slash,
    aviso online) los consulta; el veredicto sale de ``IIdentityGate``."""
    for nombre in ("is_allowed", "is_operator", "is_authorized", "operadores"):
        assert not hasattr(TelegramAuth, nombre), nombre

    from inaki.channels.telegram import bot, commands, media, turn

    for modulo in (bot, commands, media, turn):
        fuente = inspect.getsource(modulo)
        for nombre in ("auth.is_allowed(", "auth.is_operator(", "auth.is_authorized("):
            assert nombre not in fuente, (modulo.__name__, nombre)
