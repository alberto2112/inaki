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
from inaki.identity.domain.token import hashear_token
from inaki.identity.settings import IdentitySettings
from inaki.identity.tools.users_tool import UsersTool
from inaki.kernel.domain.identity import Rol
from inaki.identity.use_cases.manage_users import ManageUsersUseCase
from inaki.kernel.domain.dispatch_result import DispatchResult
from inaki.shared.channel_context import (
    TurnScope,
    reset_current_turn_scope,
    set_current_turn_scope,
)
from inaki.shared.errors import TokenInvalidoError
from inaki.shared.identity import IdentityScope, parece_token
from inaki.tools.registry import ToolRegistry

AHORA = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
PRIVADO = TurnScope("telegram", "42", IdentityScope("user", "alberto"))
GRUPO = TurnScope("telegram", "-100", None)


class FakeSender:
    """``IChannelSender`` mínimo: registra los envíos y simula el destino resuelto."""

    def __init__(self, *, conversacional: bool = True, resuelve_a: str | None = None) -> None:
        self.conversacional = conversacional
        self.resuelve_a = resuelve_a
        self.enviados: list[dict] = []

    def is_conversational(self, channel: str, agent_id: str | None) -> bool:
        return self.conversacional

    async def send_message(
        self, target: str, text: str, *, agent_id: str | None = None, record_history: bool = True
    ) -> DispatchResult:
        self.enviados.append(
            {"target": target, "text": text, "agent_id": agent_id, "record_history": record_history}
        )
        return DispatchResult(original_target=target, resolved_target=self.resuelve_a or target)

    def build_intermediate_sink(self, target: str, *, agent_id: str | None = None):
        raise NotImplementedError


@pytest.fixture
def store(tmp_path: Path) -> SqliteIdentityStore:
    return SqliteIdentityStore(IdentitySettings(db_filename=str(tmp_path / "identity.db")))


@pytest.fixture
def manage(store: SqliteIdentityStore) -> ManageUsersUseCase:
    return ManageUsersUseCase(
        store=store, settings=IdentitySettings(db_filename="x"), reloj=lambda: AHORA
    )


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def tool(manage: ManageUsersUseCase, sender: FakeSender) -> UsersTool:
    return UsersTool(manage=manage, sender=sender, agent_id="dev")


@pytest.fixture
def privado() -> Iterator[None]:
    token = set_current_turn_scope(PRIVADO)
    yield
    reset_current_turn_scope(token)


@pytest.fixture
def grupo() -> Iterator[None]:
    token = set_current_turn_scope(GRUPO)
    yield
    reset_current_turn_scope(token)


def _token_entregado(sender: FakeSender) -> str:
    assert len(sender.enviados) == 1
    for palabra in sender.enviados[0]["text"].replace("\n", " ").split():
        limpio = palabra.strip(".,:;")
        if parece_token(limpio) and "-" in limpio:
            return limpio
    raise AssertionError("el mensaje entregado no trae un token")


async def _canjea(store: SqliteIdentityStore, token: str) -> None:
    await store.canjear_atomico(hashear_token(token), "telegram", "999", "x", AHORA)


async def test_token_no_esta_en_toolresult(tool, manage, sender, privado) -> None:
    await manage.add("alberto", operador=True)

    resultado = await tool.execute(operation="token_propio")

    assert resultado.success
    token = _token_entregado(sender)
    assert token not in resultado.output
    assert token not in (resultado.error or "")
    assert token.replace("-", "") not in resultado.output
    assert sender.enviados[0]["target"] == "telegram:42"


async def test_token_propio_en_grupo_rechazado(tool, manage, sender, grupo) -> None:
    resultado = await tool.execute(operation="token_propio")

    assert not resultado.success
    assert sender.enviados == []


async def test_token_propio_sin_param_usuario(tool, manage, sender, privado, store) -> None:
    await manage.add("alberto")
    await manage.add("otro")
    assert "usuario_id" not in json.dumps(tool.parameters_schema["properties"].get("operation"))

    resultado = await tool.execute(operation="token_propio", usuario_id="otro")

    assert resultado.success
    # El token es de quien habla (identidad del turno), no del usuario que pidió el parámetro.
    with pytest.raises(TokenInvalidoError):
        await _canjea(store, "AAAA-AAAA")
    await _canjea(store, _token_entregado(sender))
    vinculos = await manage.links("alberto")
    assert [v.id_externo for v in vinculos] == ["999"]
    assert await manage.links("otro") == []


async def test_sin_outbound_rechaza(tool, manage, sender) -> None:
    await manage.add("alberto")

    sin_turno = await tool.execute(operation="token", usuario_id="alberto")
    assert not sin_turno.success
    assert "inaki users token" in (sin_turno.error or "")

    token = set_current_turn_scope(PRIVADO)
    try:
        sender.conversacional = False
        sin_canal = await tool.execute(operation="token_propio")
    finally:
        reset_current_turn_scope(token)
    assert not sin_canal.success
    assert "inaki users token" in (sin_canal.error or "")
    assert sender.enviados == []


async def test_fallback_file_invalida_y_error(tool, manage, sender, privado, store, caplog) -> None:
    await manage.add("alberto")
    sender.resuelve_a = "file:///tmp/x.log"

    with caplog.at_level(logging.ERROR):
        resultado = await tool.execute(operation="token_propio")

    assert not resultado.success
    token = _token_entregado(sender)
    assert token not in resultado.output and token not in (resultado.error or "")
    with pytest.raises(TokenInvalidoError):
        await _canjea(store, token)
    errores = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errores
    assert all(token not in r.getMessage() for r in caplog.records)


async def test_fallo_de_entrega_invalida_y_no_filtra(tool, manage, sender, privado, store) -> None:
    await manage.add("alberto")
    original = sender.send_message

    async def falla(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("boom")

    sender.send_message = falla  # type: ignore[method-assign]

    resultado = await tool.execute(operation="token_propio")

    assert not resultado.success
    with pytest.raises(TokenInvalidoError):
        await _canjea(store, _token_entregado(sender))


async def test_add_y_token_de_otro_entregan_por_la_conversacion(
    tool, manage, sender, privado
) -> None:
    alta = await tool.execute(operation="add", usuario_id="nuevo", nombre="Nuevo")
    assert alta.success
    token_add = _token_entregado(sender)
    assert token_add not in alta.output

    sender.enviados.clear()
    otro = await tool.execute(operation="token", usuario_id="nuevo")
    assert otro.success
    assert _token_entregado(sender) not in otro.output
    assert all(e["record_history"] is False for e in sender.enviados)


async def test_invitado_token_otro_rechazado_por_kernel(tool) -> None:
    registry = ToolRegistry(AsyncMock())
    registry.register(tool)

    assert registry.requires_operator("users", {"operation": "token", "usuario_id": "x"})
    assert registry.requires_operator("users", {"operation": "add", "usuario_id": "x"})
    assert not registry.requires_operator("users", {"operation": "token_propio"})


async def test_invitado_list_rechazado(tool) -> None:
    registry = ToolRegistry(AsyncMock())
    registry.register(tool)

    assert registry.requires_operator("users", {"operation": "list"})
    assert registry.requires_operator("users", {"operation": "show", "usuario_id": "x"})


async def test_operacion_desconocida_falla_cerrado(tool) -> None:
    registry = ToolRegistry(AsyncMock())
    registry.register(tool)

    assert registry.requires_operator("users", {})
    assert registry.requires_operator("users", {"operation": "borrar_todo"})
    resultado = await tool.execute(operation="borrar_todo")
    assert not resultado.success


async def test_record_history_false(tool, manage, sender, privado) -> None:
    await manage.add("alberto")

    await tool.execute(operation="token_propio")

    assert sender.enviados[0]["record_history"] is False
    assert sender.enviados[0]["agent_id"] == "dev"


async def test_registro_valida_declaracion(tool) -> None:
    assert tool.requires_operator is True
    assert tool.operation_param == "operation"
    assert tool.unlocked_operations == frozenset({"token_propio"})
    enum = tool.parameters_schema["properties"]["operation"]["enum"]
    assert "token_propio" in enum
    ToolRegistry(AsyncMock()).register(tool)  # no lanza
    assert tool.operation_of({"operation": " Token_Propio "}) == "token_propio"


async def test_operaciones_de_gestion(tool, manage) -> None:
    await manage.add("ana")

    listado = await tool.execute(operation="list")
    assert listado.success and "ana" in listado.output
    assert (await tool.execute(operation="show", usuario_id="ana")).success
    assert (await tool.execute(operation="rename", usuario_id="ana", nombre="Ana P")).success
    assert (await tool.execute(operation="role", usuario_id="ana", rol="operador")).success
    assert (await tool.execute(operation="agents", usuario_id="ana", agentes=["dev"])).success
    assert (await tool.execute(operation="links", usuario_id="ana")).success
    assert (await tool.execute(operation="revoke", usuario_id="ana")).success
    faltante = await tool.execute(operation="show", usuario_id="nadie")
    assert not faltante.success


async def test_operador_como_string_false_no_da_operador(tool, manage, privado) -> None:
    """El LLM puede mandar ``"false"``: no es un operador."""
    await tool.execute(operation="add", usuario_id="ana", operador="false")

    assert (await manage.show("ana")).rol == Rol.INVITADO


async def test_agentes_como_string_en_la_tool(tool, manage, privado) -> None:
    await tool.execute(operation="add", usuario_id="ana", agentes="dev,ops")

    assert (await manage.show("ana")).agentes == frozenset({"dev", "ops"})
