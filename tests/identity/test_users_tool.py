"""Tests de la tool ``users`` — UID-5, UID-6, UM-2, UM-3, UM-5, CI-4, CI-5 (SQLite real)."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import hash_token
from inaki.identity.settings import IdentitySettings
from inaki.identity.tools.users_tool import UsersTool
from inaki.kernel.domain.identity import UserRole
from inaki.identity.use_cases.manage_users import ManageUsersUseCase
from inaki.kernel.domain.dispatch_result import DispatchResult
from inaki.shared.channel_context import (
    TurnScope,
    reset_current_turn_scope,
    set_current_turn_scope,
)
from inaki.shared.errors import InvalidTokenError
from inaki.shared.identity import IdentityScope, looks_like_token
from inaki.tools.registry import ToolRegistry

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
PRIVATE = TurnScope("telegram", "42", IdentityScope("user", "alberto"))
GROUP = TurnScope("telegram", "-100", None)


class FakeSender:
    """``IChannelSender`` mínimo: registra los envíos y simula el destino resuelto."""

    def __init__(self, *, conversational: bool = True, resolves_to: str | None = None) -> None:
        self.conversational = conversational
        self.resolves_to = resolves_to
        self.sent: list[dict] = []

    def is_conversational(self, channel: str, agent_id: str | None) -> bool:
        return self.conversational

    async def send_message(
        self,
        target: str,
        text: str,
        *,
        agent_id: str | None = None,
        record_history: bool = True,
        secret: bool = False,
    ) -> DispatchResult:
        self.sent.append(
            {
                "target": target,
                "text": text,
                "agent_id": agent_id,
                "record_history": record_history,
                "secret": secret,
            }
        )
        return DispatchResult(original_target=target, resolved_target=self.resolves_to or target)

    def build_intermediate_sink(self, target: str, *, agent_id: str | None = None):
        raise NotImplementedError

    async def history_scope(self, target: str, *, agent_id: str | None = None) -> tuple[str, str]:
        raise NotImplementedError


@pytest.fixture
def store(tmp_path: Path) -> SqliteIdentityStore:
    return SqliteIdentityStore(IdentitySettings(db_filename=str(tmp_path / "identity.db")))


@pytest.fixture
def manage(store: SqliteIdentityStore) -> ManageUsersUseCase:
    return ManageUsersUseCase(
        store=store, settings=IdentitySettings(db_filename="x"), clock=lambda: NOW
    )


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def tool(manage: ManageUsersUseCase, sender: FakeSender) -> UsersTool:
    return UsersTool(manage=manage, sender=sender, agent_id="dev")


@pytest.fixture
def private() -> Iterator[None]:
    token = set_current_turn_scope(PRIVATE)
    yield
    reset_current_turn_scope(token)


@pytest.fixture
def group() -> Iterator[None]:
    token = set_current_turn_scope(GROUP)
    yield
    reset_current_turn_scope(token)


def _delivered_token(sender: FakeSender) -> str:
    assert len(sender.sent) == 1
    for word in sender.sent[0]["text"].replace("\n", " ").split():
        clean = word.strip(".,:;")
        if looks_like_token(clean) and "-" in clean:
            return clean
    raise AssertionError("el mensaje entregado no trae un token")


async def _redeems(store: SqliteIdentityStore, token: str) -> None:
    await store.redeem_atomic(hash_token(token), "telegram", "999", "x", NOW)


async def test_token_not_in_toolresult(tool, manage, sender, private) -> None:
    await manage.add("alberto", operator=True)

    result = await tool.execute(operation="token_propio")

    assert result.success
    token = _delivered_token(sender)
    assert token not in result.output
    assert token not in (result.error or "")
    assert token.replace("-", "") not in result.output
    assert sender.sent[0]["target"] == "telegram:42"


async def test_own_token_in_group_rejected(tool, manage, sender, group) -> None:
    result = await tool.execute(operation="token_propio")

    assert not result.success
    assert sender.sent == []


async def test_own_token_without_user_param(tool, manage, sender, private, store) -> None:
    await manage.add("alberto")
    await manage.add("otro")
    assert "usuario_id" not in json.dumps(tool.parameters_schema["properties"].get("operation"))

    result = await tool.execute(operation="token_propio", usuario_id="otro")

    assert result.success
    # El token es de quien habla (identidad del turno), no del usuario que pidió el parámetro.
    with pytest.raises(InvalidTokenError):
        await _redeems(store, "AAAA-AAAA")
    await _redeems(store, _delivered_token(sender))
    links = await manage.links("alberto")
    assert [v.external_id for v in links] == ["999"]
    assert await manage.links("otro") == []


async def test_without_outbound_rejects(tool, manage, sender) -> None:
    await manage.add("alberto")

    without_turn = await tool.execute(operation="token", usuario_id="alberto")
    assert not without_turn.success
    assert "inaki users token" in (without_turn.error or "")

    token = set_current_turn_scope(PRIVATE)
    try:
        sender.conversational = False
        no_channel = await tool.execute(operation="token_propio")
    finally:
        reset_current_turn_scope(token)
    assert not no_channel.success
    assert "inaki users token" in (no_channel.error or "")
    assert sender.sent == []


async def test_file_fallback_invalidates_and_errors(
    tool, manage, sender, private, store, caplog
) -> None:
    await manage.add("alberto")
    sender.resolves_to = "file:///tmp/x.log"

    with caplog.at_level(logging.ERROR):
        result = await tool.execute(operation="token_propio")

    assert not result.success
    token = _delivered_token(sender)
    assert token not in result.output and token not in (result.error or "")
    with pytest.raises(InvalidTokenError):
        await _redeems(store, token)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors
    assert all(token not in r.getMessage() for r in caplog.records)


async def test_delivery_failure_invalidates_and_does_not_leak(
    tool, manage, sender, private, store
) -> None:
    await manage.add("alberto")
    original = sender.send_message

    async def failure(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("boom")

    sender.send_message = failure  # type: ignore[method-assign]

    result = await tool.execute(operation="token_propio")

    assert not result.success
    with pytest.raises(InvalidTokenError):
        await _redeems(store, _delivered_token(sender))


async def test_add_and_other_token_deliver_via_conversation(tool, manage, sender, private) -> None:
    created = await tool.execute(operation="add", usuario_id="nuevo", nombre="Nuevo")
    assert created.success
    token_add = _delivered_token(sender)
    assert token_add not in created.output

    sender.sent.clear()
    other = await tool.execute(operation="token", usuario_id="nuevo")
    assert other.success
    assert _delivered_token(sender) not in other.output
    assert all(e["record_history"] is False for e in sender.sent)


async def test_guest_token_other_rejected_by_kernel(tool) -> None:
    registry = ToolRegistry(AsyncMock())
    registry.register(tool)

    assert registry.requires_operator("users", {"operation": "token", "usuario_id": "x"})
    assert registry.requires_operator("users", {"operation": "add", "usuario_id": "x"})
    assert not registry.requires_operator("users", {"operation": "token_propio"})


async def test_guest_list_rejected(tool) -> None:
    registry = ToolRegistry(AsyncMock())
    registry.register(tool)

    assert registry.requires_operator("users", {"operation": "list"})
    assert registry.requires_operator("users", {"operation": "show", "usuario_id": "x"})


async def test_unknown_operation_fails_closed(tool) -> None:
    registry = ToolRegistry(AsyncMock())
    registry.register(tool)

    assert registry.requires_operator("users", {})
    assert registry.requires_operator("users", {"operation": "borrar_todo"})
    result = await tool.execute(operation="borrar_todo")
    assert not result.success


async def test_record_history_false(tool, manage, sender, private) -> None:
    await manage.add("alberto")

    await tool.execute(operation="token_propio")

    assert sender.sent[0]["record_history"] is False
    assert sender.sent[0]["secret"] is True
    assert sender.sent[0]["agent_id"] == "dev"


async def test_registration_validates_declaration(tool) -> None:
    assert tool.requires_operator is True
    assert tool.operation_param == "operation"
    assert tool.unlocked_operations == frozenset({"token_propio"})
    enum = tool.parameters_schema["properties"]["operation"]["enum"]
    assert "token_propio" in enum
    ToolRegistry(AsyncMock()).register(tool)  # no lanza
    assert tool.operation_of({"operation": " Token_Propio "}) == "token_propio"


async def test_management_operations(tool, manage) -> None:
    await manage.add("ana")

    listing = await tool.execute(operation="list")
    assert listing.success and "ana" in listing.output
    assert (await tool.execute(operation="show", usuario_id="ana")).success
    assert (await tool.execute(operation="rename", usuario_id="ana", nombre="Ana P")).success
    assert (await tool.execute(operation="role", usuario_id="ana", rol="operator")).success
    assert (await tool.execute(operation="agents", usuario_id="ana", agentes=["dev"])).success
    assert (await tool.execute(operation="links", usuario_id="ana")).success
    assert (await tool.execute(operation="revoke", usuario_id="ana")).success
    missing = await tool.execute(operation="show", usuario_id="nadie")
    assert not missing.success


async def test_operator_as_string_false_gives_no_operator(tool, manage, private) -> None:
    """El LLM puede mandar ``"false"``: no es un operador."""
    await tool.execute(operation="add", usuario_id="ana", operator="false")

    assert (await manage.show("ana")).role == UserRole.GUEST


async def test_agents_as_string_in_tool(tool, manage, private) -> None:
    await tool.execute(operation="add", usuario_id="ana", agentes="dev,ops")

    assert (await manage.show("ana")).agents == frozenset({"dev", "ops"})


async def test_output_keys_are_a_stable_contract(tool, manage, store, private) -> None:
    """La salida de la tool la lee el LLM: sus claves no siguen los campos del dominio."""
    import json

    _, generated = await manage.add("ana", agents=["ops", "dev"])
    await _redeems(store, generated.display())

    (user,) = json.loads((await tool.execute(operation="list")).output)
    assert set(user) == {"id", "nombre", "rol", "agentes", "creado_en", "revocado_en"}
    assert user["agentes"] == ["dev", "ops"]

    (link,) = json.loads((await tool.execute(operation="links", usuario_id="ana")).output)
    assert set(link) == {
        "canal",
        "id_externo",
        "usuario_id",
        "etiqueta",
        "creado_en",
        "reetiquetado_en",
    }


async def test_delivered_token_carries_server_fingerprint(manage, sender, private) -> None:
    tool = UsersTool(
        manage=manage,
        sender=sender,
        agent_id="dev",
        server_fingerprint=lambda: "ABCD-EFGH-JKMN-PQRS",
    )
    await manage.add("alberto", operator=True)

    result = await tool.execute(operation="token_propio")

    assert result.success
    assert "Huella del servidor: ABCD-EFGH-JKMN-PQRS" in sender.sent[0]["text"]
    assert _delivered_token(sender) != "ABCD-EFGH-JKMN-PQRS"


async def test_delivered_token_without_certificate_has_no_fingerprint(
    manage, sender, private
) -> None:
    tool = UsersTool(manage=manage, sender=sender, agent_id="dev", server_fingerprint=lambda: None)
    await manage.add("alberto", operator=True)

    await tool.execute(operation="token_propio")

    assert "Huella" not in sender.sent[0]["text"]
