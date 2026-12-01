"""``CompuertaTelegram``: quién es el remitente ANTES de persistir nada.

Privado: ``gate.resolver`` → ``Admision(("user", id), es_operador=rol==operador)``. No
vinculado: silencio si está bloqueado, canje si el texto tiene forma de token, y si no
"No te conozco". Grupo: ``allowed_chat_ids`` → ``Admision(("telegram", chat), False)``,
sin consultar al gate, y un token pegado jamás canjea.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.channels.telegram.auth import TelegramAuth
from inaki.channels.telegram.compuerta import Admision, CompuertaTelegram
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.shared.identity import IdentityScope

TOKEN = "ABCD-2345"
NO_CONOZCO = "No te conozco. Mandame tu token de registro."
INVALIDO = "Token inválido o vencido."
SIN_AGENTE = "Este agente no está habilitado para tu usuario."

ANA = UsuarioResuelto(usuario_id="ana", nombre="Ana", rol=Rol.INVITADO)
ALBERTO = UsuarioResuelto(usuario_id="alberto", nombre="Alberto", rol=Rol.OPERADOR)


def _update(
    *,
    user_id: int = 7,
    chat_type: str = "private",
    chat_id: int | None = None,
    text: str | None = "hola",
    username: str | None = "ana",
    first_name: str = "Ana",
) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_user.username = username
    update.effective_user.first_name = first_name
    update.effective_chat.type = chat_type
    update.effective_chat.id = user_id if chat_id is None else chat_id
    update.effective_chat.send_message = AsyncMock()
    update.message.text = text
    update.message.delete = AsyncMock()
    update.message.reply_text = AsyncMock()
    return update


def _compuerta(gate, *, chats: tuple[str, ...] = ("-100",), agent_id: str = "inaki"):
    return CompuertaTelegram(gate=gate, auth=TelegramAuth(chats), agent_id=agent_id)


def _dicho(update: MagicMock) -> list[str]:
    return [c.args[0] for c in update.effective_chat.send_message.call_args_list]


async def test_privado_no_vinculado_no_conozco(fake_identity_gate) -> None:
    update = _update(text="hola")

    admision = await _compuerta(fake_identity_gate).admitir(update)

    assert admision is None
    assert _dicho(update) == [NO_CONOZCO]
    assert fake_identity_gate.canjes == []


async def test_token_valido_canjea_borra_msg_saluda(fake_identity_gate) -> None:
    fake_identity_gate.registrar_token(TOKEN, ALBERTO)
    update = _update(text=TOKEN)

    admision = await _compuerta(fake_identity_gate).admitir(update)

    assert admision is None  # el mensaje del token NO es un turno
    update.message.delete.assert_awaited_once()
    assert _dicho(update) == ["Hola, Alberto"]
    assert fake_identity_gate.canjes == [(TOKEN, "telegram", "7", "@ana", "inaki")]


async def test_token_valido_saluda_aunque_no_se_pueda_borrar(fake_identity_gate) -> None:
    fake_identity_gate.registrar_token(TOKEN, ANA)
    update = _update(text=TOKEN)
    update.message.delete.side_effect = RuntimeError("sin permiso")

    await _compuerta(fake_identity_gate).admitir(update)

    assert _dicho(update) == ["Hola, Ana"]


async def test_token_invalido_vencido_responde(fake_identity_gate) -> None:
    update = _update(text="ZZZZ-2345")

    admision = await _compuerta(fake_identity_gate).admitir(update)

    assert admision is None
    assert _dicho(update) == [INVALIDO]
    update.message.delete.assert_not_awaited()


async def test_reenvio_token_invalido(fake_identity_gate) -> None:
    fake_identity_gate.registrar_token(TOKEN, ANA)
    compuerta = _compuerta(fake_identity_gate)
    await compuerta.admitir(_update(user_id=7, text=TOKEN))
    otra = _update(user_id=8, text=TOKEN)

    await compuerta.admitir(otra)

    assert _dicho(otra) == [INVALIDO]


async def test_bloqueado_silencio(fake_identity_gate) -> None:
    fake_identity_gate.bloquear("telegram", "7")
    update = _update(text=TOKEN)

    admision = await _compuerta(fake_identity_gate).admitir(update)

    assert admision is None
    assert _dicho(update) == []
    assert fake_identity_gate.canjes == []


async def test_canjes_agotados_en_el_intento_callan(fake_identity_gate) -> None:
    """El 6º intento lo rechaza el gate con ``CanjesAgotadosError``: silencio."""
    update = _update(text=TOKEN)
    fake_identity_gate.esta_bloqueado = AsyncMock(return_value=False)
    fake_identity_gate.bloquear("telegram", "7")

    await _compuerta(fake_identity_gate).canjear_desde(update, TOKEN)

    assert _dicho(update) == []


async def test_vinculado_identidad_user(fake_identity_gate) -> None:
    fake_identity_gate.registrar("telegram", "7", ANA)

    admision = await _compuerta(fake_identity_gate).admitir(_update())

    assert admision == Admision(identidad=IdentityScope("user", "ana"), es_operador=False)


@pytest.mark.parametrize(
    ("usuario", "chat_type", "esperado"),
    [
        (ALBERTO, "private", True),
        (ANA, "private", False),
        (None, "private", None),  # revocado: el gate lo resuelve como no vinculado
        (ALBERTO, "supergroup", False),
    ],
    ids=["operador-privado", "invitado-privado", "revocado", "operador-en-grupo"],
)
async def test_tabla_es_operador(fake_identity_gate, usuario, chat_type, esperado) -> None:
    if usuario is not None:
        fake_identity_gate.registrar("telegram", "7", usuario)
    update = _update(chat_type=chat_type, chat_id=-100 if chat_type != "private" else None)

    admision = await _compuerta(fake_identity_gate).admitir(update)

    if esperado is None:
        assert admision is None
    else:
        assert admision is not None
        assert admision.es_operador is esperado


async def test_grupo_sin_compuerta_identidad_del_grupo(fake_identity_gate) -> None:
    update = _update(chat_type="supergroup", chat_id=-100, text="hola a todos")

    admision = await _compuerta(fake_identity_gate).admitir(update)

    assert admision == Admision(identidad=IdentityScope("telegram", "-100"), es_operador=False)
    assert fake_identity_gate.consultas == []
    assert _dicho(update) == []


async def test_grupo_no_permitido_silencio(fake_identity_gate) -> None:
    update = _update(chat_type="group", chat_id=-999)

    assert await _compuerta(fake_identity_gate).admitir(update) is None
    assert _dicho(update) == []


async def test_grupo_operador_vinculado_no_es_operador(fake_identity_gate) -> None:
    fake_identity_gate.registrar("telegram", "7", ALBERTO)
    update = _update(chat_type="supergroup", chat_id=-100)

    admision = await _compuerta(fake_identity_gate).admitir(update)

    assert admision == Admision(identidad=IdentityScope("telegram", "-100"), es_operador=False)


async def test_token_en_grupo_no_canjea(fake_identity_gate) -> None:
    fake_identity_gate.registrar_token(TOKEN, ANA)
    update = _update(chat_type="supergroup", chat_id=-100, text=TOKEN)

    compuerta = _compuerta(fake_identity_gate)
    admision = await compuerta.admitir(update)
    await compuerta.canjear_desde(update, TOKEN)

    assert admision is not None  # sigue siendo un mensaje de grupo más
    assert fake_identity_gate.canjes == []
    update.message.delete.assert_not_awaited()
    assert _dicho(update) == []


async def test_vinculado_sin_agente_linea_fija(fake_identity_gate) -> None:
    restringido = UsuarioResuelto(
        usuario_id="ana", nombre="Ana", rol=Rol.INVITADO, agentes=("otro",)
    )
    fake_identity_gate.registrar("telegram", "7", restringido)
    update = _update()

    admision = await _compuerta(fake_identity_gate, agent_id="inaki").admitir(update)

    assert admision is None
    assert _dicho(update) == [SIN_AGENTE]


@pytest.mark.parametrize(
    ("username", "first_name", "etiqueta"),
    [("ana", "Ana", "@ana"), (None, "Ana", "Ana")],
    ids=["con-username", "sin-username"],
)
async def test_etiqueta_del_vinculo(fake_identity_gate, username, first_name, etiqueta) -> None:
    fake_identity_gate.registrar_token(TOKEN, ANA)
    update = _update(text=TOKEN, username=username, first_name=first_name)

    await _compuerta(fake_identity_gate).admitir(update)

    assert fake_identity_gate.canjes[0][3] == etiqueta


async def test_update_sin_usuario_o_chat_se_rechaza(fake_identity_gate) -> None:
    update = MagicMock()
    update.effective_user = None
    assert await _compuerta(fake_identity_gate).admitir(update) is None
    update = MagicMock()
    update.effective_chat = None
    assert await _compuerta(fake_identity_gate).admitir(update) is None


async def test_album_rechazado_responde_una_sola_vez(fake_identity_gate) -> None:
    """Un álbum de un no vinculado son N updates con el mismo ``media_group_id``: se
    responde UNA vez por álbum, no una por foto (spam y límite de envíos de Telegram)."""
    compuerta = _compuerta(fake_identity_gate)
    fotos = [_update(text=None) for _ in range(4)]
    for foto in fotos:
        foto.message.media_group_id = "album-1"

    for foto in fotos:
        assert await compuerta.admitir(foto) is None

    assert sum(len(_dicho(f)) for f in fotos) == 1
    assert _dicho(fotos[0]) == [NO_CONOZCO]

    otro = _update(text=None)
    otro.message.media_group_id = "album-2"
    await compuerta.admitir(otro)
    assert _dicho(otro) == [NO_CONOZCO]  # otro álbum sí vuelve a responder


async def test_album_de_vinculado_sin_agente_responde_una_sola_vez(fake_identity_gate) -> None:
    from tests.channels.telegram.conftest import ANA

    fake_identity_gate.registrar("telegram", "7", ANA.model_copy(update={"agentes": ("otro",)}))
    compuerta = _compuerta(fake_identity_gate)
    fotos = [_update(text=None) for _ in range(3)]
    for foto in fotos:
        foto.message.media_group_id = "album-x"
        await compuerta.admitir(foto)

    assert sum(len(_dicho(f)) for f in fotos) == 1
