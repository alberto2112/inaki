"""``ConversationHistory``: administrar el historial sin correr un turno."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from inaki.kernel.conversation_history import ConversationHistory
from inaki.shared.message import Message, Role


def _history(store: AsyncMock | None = None) -> tuple[ConversationHistory, AsyncMock]:
    store = store or AsyncMock()
    return ConversationHistory(store, "dev"), store


async def test_get_history_hides_tool_plumbing() -> None:
    uc, store = _history()
    store.load.return_value = [
        Message(role=Role.USER, content="hola"),
        Message(role=Role.TOOL, content="{...}"),
        Message(role=Role.ASSISTANT, content="chau"),
    ]

    view = await uc.get_history()

    assert [m.role for m in view] == [Role.USER, Role.ASSISTANT]
    store.load.assert_awaited_once_with("dev")


async def test_get_history_empty() -> None:
    uc, store = _history()
    store.load.return_value = []
    assert await uc.get_history() == []


async def test_clear_history_deletes_all_or_one_scope() -> None:
    uc, store = _history()

    await uc.clear_history()
    await uc.clear_history(channel="telegram", chat_id="42")

    assert store.clear.await_args_list[0].args == ("dev",)
    assert store.clear.await_args_list[0].kwargs == {"channel": None, "chat_id": None}
    assert store.clear.await_args_list[1].kwargs == {"channel": "telegram", "chat_id": "42"}


async def test_clear_history_propagates_exceptions() -> None:
    uc, store = _history()
    store.clear.side_effect = RuntimeError("db bloqueada")
    with pytest.raises(RuntimeError, match="db bloqueada"):
        await uc.clear_history()


async def test_record_persists_with_correct_role_and_snapshot_returns_its_id() -> None:
    uc, store = _history()
    store.append.return_value = 7

    await uc.record_user_message("hola", "telegram", "42")
    history_id = await uc.record_photo_message("@photo ...", "telegram", "42")
    await uc.record_assistant_message("transcripción", "telegram", "42")

    roles = [c.args[1].role for c in store.append.await_args_list]
    assert roles == [Role.USER, Role.USER, Role.ASSISTANT]
    assert history_id == 7
    assert store.append.await_args_list[0].kwargs == {"channel": "telegram", "chat_id": "42"}


async def test_update_message_content_delegates_to_store() -> None:
    uc, store = _history()
    store.update_content.return_value = True

    assert await uc.update_message_content(7, "@photo ... @analysis ...") is True
    store.update_content.assert_awaited_once_with("dev", 7, "@photo ... @analysis ...")
