"""``TelegramGate``: quién es el remitente ANTES de persistir nada.

Privado: ``gate.resolver`` → ``Admision(("user", id), es_operador=rol==operador)``. No
vinculado: silencio si está bloqueado, canje si el texto tiene forma de token, y si no
"No te conozco". Grupo: ``allowed_chat_ids`` → ``Admision(("telegram", chat), False)``,
sin consultar al gate, y un token pegado jamás canjea.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.channels.telegram.auth import TelegramAuth
from inaki.channels.telegram.identity_gate import Admission, TelegramGate
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.shared.identity import IdentityScope

TOKEN = "ABCD-2345"
DONT_KNOW_YOU = "No te conozco. Mandame tu token de registro."
INVALID = "Token inválido o vencido."
NO_AGENT = "Este agente no está habilitado para tu usuario."

ANA = ResolvedUser(user_id="ana", name="Ana", role=UserRole.GUEST)
ALBERTO = ResolvedUser(user_id="alberto", name="Alberto", role=UserRole.OPERATOR)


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


def _gate(gate, *, chats: tuple[str, ...] = ("-100",), agent_id: str = "inaki"):
    return TelegramGate(gate=gate, auth=TelegramAuth(chats), agent_id=agent_id)


def _said(update: MagicMock) -> list[str]:
    return [c.args[0] for c in update.effective_chat.send_message.call_args_list]


async def test_unlinked_private_dont_know_you(fake_identity_gate) -> None:
    update = _update(text="hola")

    admission = await _gate(fake_identity_gate).admit(update)

    assert admission is None
    assert _said(update) == [DONT_KNOW_YOU]
    assert fake_identity_gate.redemptions == []


async def test_valid_token_redeems_deletes_msg_greets(fake_identity_gate) -> None:
    fake_identity_gate.register_token(TOKEN, ALBERTO)
    update = _update(text=TOKEN)

    admission = await _gate(fake_identity_gate).admit(update)

    assert admission is None  # el mensaje del token NO es un turno
    update.message.delete.assert_awaited_once()
    assert _said(update) == ["Hola, Alberto"]
    assert fake_identity_gate.redemptions == [(TOKEN, "telegram", "7", "@ana", "inaki")]


async def test_valid_token_greets_even_if_cannot_delete(fake_identity_gate) -> None:
    fake_identity_gate.register_token(TOKEN, ANA)
    update = _update(text=TOKEN)
    update.message.delete.side_effect = RuntimeError("sin permiso")

    await _gate(fake_identity_gate).admit(update)

    assert _said(update) == ["Hola, Ana"]


async def test_invalid_expired_token_replies(fake_identity_gate) -> None:
    update = _update(text="ZZZZ-2345")

    admission = await _gate(fake_identity_gate).admit(update)

    assert admission is None
    assert _said(update) == [INVALID]
    update.message.delete.assert_not_awaited()


async def test_resend_invalid_token(fake_identity_gate) -> None:
    fake_identity_gate.register_token(TOKEN, ANA)
    identity_gate = _gate(fake_identity_gate)
    await identity_gate.admit(_update(user_id=7, text=TOKEN))
    other = _update(user_id=8, text=TOKEN)

    await identity_gate.admit(other)

    assert _said(other) == [INVALID]


async def test_blocked_silence(fake_identity_gate) -> None:
    fake_identity_gate.block("telegram", "7")
    update = _update(text=TOKEN)

    admission = await _gate(fake_identity_gate).admit(update)

    assert admission is None
    assert _said(update) == []
    assert fake_identity_gate.redemptions == []


async def test_redemptions_exhausted_on_attempt_stay_silent(fake_identity_gate) -> None:
    """El 6º intento lo rechaza el gate con ``RedemptionsExhaustedError``: silencio."""
    update = _update(text=TOKEN)
    fake_identity_gate.is_blocked = AsyncMock(return_value=False)
    fake_identity_gate.block("telegram", "7")

    await _gate(fake_identity_gate).redeem_from(update, TOKEN)

    assert _said(update) == []


async def test_linked_identity_user(fake_identity_gate) -> None:
    fake_identity_gate.register("telegram", "7", ANA)

    admission = await _gate(fake_identity_gate).admit(_update())

    assert admission == Admission(identity=IdentityScope("user", "ana"), is_operator=False)


@pytest.mark.parametrize(
    ("user", "chat_type", "expected"),
    [
        (ALBERTO, "private", True),
        (ANA, "private", False),
        (None, "private", None),  # revocado: el gate lo resuelve como no vinculado
        (ALBERTO, "supergroup", False),
    ],
    ids=["operador-privado", "invitado-privado", "revocado", "operador-en-grupo"],
)
async def test_is_operator_table(fake_identity_gate, user, chat_type, expected) -> None:
    if user is not None:
        fake_identity_gate.register("telegram", "7", user)
    update = _update(chat_type=chat_type, chat_id=-100 if chat_type != "private" else None)

    admission = await _gate(fake_identity_gate).admit(update)

    if expected is None:
        assert admission is None
    else:
        assert admission is not None
        assert admission.is_operator is expected


async def test_group_without_gate_group_identity(fake_identity_gate) -> None:
    update = _update(chat_type="supergroup", chat_id=-100, text="hola a todos")

    admission = await _gate(fake_identity_gate).admit(update)

    assert admission == Admission(identity=IdentityScope("telegram", "-100"), is_operator=False)
    assert fake_identity_gate.queries == []
    assert _said(update) == []


async def test_disallowed_group_silence(fake_identity_gate) -> None:
    update = _update(chat_type="group", chat_id=-999)

    assert await _gate(fake_identity_gate).admit(update) is None
    assert _said(update) == []


async def test_group_linked_operator_is_not_operator(fake_identity_gate) -> None:
    fake_identity_gate.register("telegram", "7", ALBERTO)
    update = _update(chat_type="supergroup", chat_id=-100)

    admission = await _gate(fake_identity_gate).admit(update)

    assert admission == Admission(identity=IdentityScope("telegram", "-100"), is_operator=False)


async def test_token_in_group_does_not_redeem(fake_identity_gate) -> None:
    fake_identity_gate.register_token(TOKEN, ANA)
    update = _update(chat_type="supergroup", chat_id=-100, text=TOKEN)

    identity_gate = _gate(fake_identity_gate)
    admission = await identity_gate.admit(update)
    await identity_gate.redeem_from(update, TOKEN)

    assert admission is not None  # sigue siendo un mensaje de grupo más
    assert fake_identity_gate.redemptions == []
    update.message.delete.assert_not_awaited()
    assert _said(update) == []


async def test_linked_without_agent_fixed_line(fake_identity_gate) -> None:
    restricted = ResolvedUser(
        user_id="ana", name="Ana", role=UserRole.GUEST, agents=("otro",)
    )
    fake_identity_gate.register("telegram", "7", restricted)
    update = _update()

    admission = await _gate(fake_identity_gate, agent_id="inaki").admit(update)

    assert admission is None
    assert _said(update) == [NO_AGENT]


@pytest.mark.parametrize(
    ("username", "first_name", "label"),
    [("ana", "Ana", "@ana"), (None, "Ana", "Ana")],
    ids=["con-username", "sin-username"],
)
async def test_link_label(fake_identity_gate, username, first_name, label) -> None:
    fake_identity_gate.register_token(TOKEN, ANA)
    update = _update(text=TOKEN, username=username, first_name=first_name)

    await _gate(fake_identity_gate).admit(update)

    assert fake_identity_gate.redemptions[0][3] == label


async def test_update_without_user_or_chat_is_rejected(fake_identity_gate) -> None:
    update = MagicMock()
    update.effective_user = None
    assert await _gate(fake_identity_gate).admit(update) is None
    update = MagicMock()
    update.effective_chat = None
    assert await _gate(fake_identity_gate).admit(update) is None


async def test_rejected_album_replies_only_once(fake_identity_gate) -> None:
    """Un álbum de un no vinculado son N updates con el mismo ``media_group_id``: se
    responde UNA vez por álbum, no una por foto (spam y límite de envíos de Telegram)."""
    identity_gate = _gate(fake_identity_gate)
    photos = [_update(text=None) for _ in range(4)]
    for photo in photos:
        photo.message.media_group_id = "album-1"

    for photo in photos:
        assert await identity_gate.admit(photo) is None

    assert sum(len(_said(f)) for f in photos) == 1
    assert _said(photos[0]) == [DONT_KNOW_YOU]

    other = _update(text=None)
    other.message.media_group_id = "album-2"
    await identity_gate.admit(other)
    assert _said(other) == [DONT_KNOW_YOU]  # otro álbum sí vuelve a responder


async def test_album_from_linked_without_agent_replies_only_once(fake_identity_gate) -> None:
    from tests.channels.telegram.conftest import ANA

    fake_identity_gate.register("telegram", "7", ANA.model_copy(update={"agents": ("otro",)}))
    identity_gate = _gate(fake_identity_gate)
    photos = [_update(text=None) for _ in range(3)]
    for photo in photos:
        photo.message.media_group_id = "album-x"
        await identity_gate.admit(photo)

    assert sum(len(_said(f)) for f in photos) == 1
