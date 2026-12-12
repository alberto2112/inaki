"""Tests de ``ManageUsersUseCase`` — UID-1/4/7/11/12/13, UM-1, CI-1, CI-13 (SQLite real)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import OrigenToken, hashear_token
from inaki.identity.settings import IdentitySettings
from inaki.identity.use_cases.manage_users import ManageUsersUseCase
from inaki.kernel.domain.identity import Rol
from inaki.shared.errors import (
    TokenInvalidoError,
    UsuarioNoEncontradoError,
    UsuarioYaExisteError,
)
from inaki.shared.identity import parece_token

AHORA = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path: Path) -> SqliteIdentityStore:
    return SqliteIdentityStore(IdentitySettings(db_filename=str(tmp_path / "identity.db")))


@pytest.fixture
def uc(store: SqliteIdentityStore) -> ManageUsersUseCase:
    return ManageUsersUseCase(
        store=store,
        settings=IdentitySettings(
            db_filename="x", token_ttl_invitacion_hours=24, token_ttl_autoservicio_minutes=15
        ),
        reloj=lambda: AHORA,
    )


async def test_add_operador_imprime_token(uc, store) -> None:
    usuario, token = await uc.add("alberto", operador=True)

    assert (usuario.id, usuario.rol, usuario.agentes) == ("alberto", Rol.OPERATOR, None)
    assert parece_token(token.mostrar())
    # El token canjea: el primero sale del CLI y es de invitación (24 h).
    _, vinculo = await store.canjear_atomico(token.sha256, "telegram", "1", "x", AHORA)
    assert vinculo.usuario_id == "alberto"


async def test_add_duplicado_falla(uc) -> None:
    await uc.add("alberto", operador=True)

    with pytest.raises(UsuarioYaExisteError):
        await uc.add("alberto")


async def test_add_slug_invalido_falla(uc) -> None:
    with pytest.raises(ValueError, match="Slug de usuario inválido"):
        await uc.add("A_1")


async def test_token_nuevo_invalida_anterior(uc, store) -> None:
    _, primero = await uc.add("alberto")
    segundo = await uc.token("alberto")

    with pytest.raises(TokenInvalidoError):
        await store.canjear_atomico(primero.sha256, "telegram", "1", "x", AHORA)
    await store.canjear_atomico(segundo.sha256, "telegram", "1", "x", AHORA)


async def test_token_origen_y_ttl(uc, store, tmp_path) -> None:
    await uc.add("alberto")
    invitacion = await uc.token("alberto")
    autoservicio = await uc.token("alberto", origen=OrigenToken.AUTOSERVICIO)

    # Autoservicio: 15 min. Venció a los 16; la invitación (24 h) seguiría vigente.
    tarde = AHORA + timedelta(minutes=16)
    with pytest.raises(TokenInvalidoError):
        await store.canjear_atomico(autoservicio.sha256, "telegram", "1", "x", tarde)
    assert hashear_token(invitacion.mostrar()) == invitacion.sha256


async def test_token_de_usuario_inexistente_o_revocado_falla(uc) -> None:
    with pytest.raises(UsuarioNoEncontradoError):
        await uc.token("nadie")
    await uc.add("alberto")
    await uc.revoke("alberto")
    with pytest.raises(UsuarioNoEncontradoError, match="revocado"):
        await uc.token("alberto")


async def test_revoke_inmediato_resolver_none(uc, store) -> None:
    _, token = await uc.add("alberto", operador=True)
    await store.canjear_atomico(token.sha256, "telegram", "1", "x", AHORA)
    assert await store.resolver("telegram", "1") is not None

    await uc.revoke("alberto")

    assert await store.resolver("telegram", "1") is None


async def test_revoke_inexistente_falla(uc) -> None:
    with pytest.raises(UsuarioNoEncontradoError):
        await uc.revoke("nadie")


async def test_remove_borra_usuario_tokens_y_vinculos(uc, store) -> None:
    _, token = await uc.add("alberto", operador=True)
    await store.canjear_atomico(token.sha256, "telegram", "1", "x", AHORA)
    await uc.token("alberto")  # un token pendiente también debe irse
    await uc.revoke("alberto")

    await uc.remove("alberto")

    assert await store.obtener_usuario("alberto") is None
    assert await store.resolver("telegram", "1") is None
    # El ID queda libre: se puede volver a crear y la puerta vuelve a poder vincularse.
    _, nuevo = await uc.add("alberto")
    await store.canjear_atomico(nuevo.sha256, "telegram", "1", "x", AHORA)
    assert await store.resolver("telegram", "1") is not None


async def test_remove_inexistente_falla(uc) -> None:
    with pytest.raises(UsuarioNoEncontradoError):
        await uc.remove("nadie")


async def test_unlink_borra_vinculo(uc, store) -> None:
    _, token = await uc.add("alberto")
    await store.canjear_atomico(token.sha256, "telegram", "1", "x", AHORA)

    assert await uc.unlink("telegram", "1") is True

    assert await store.resolver("telegram", "1") is None
    assert await uc.links("alberto") == []
    assert await uc.unlink("telegram", "1") is False


async def test_role_y_agents_y_rename(uc) -> None:
    await uc.add("alberto")

    await uc.role("alberto", Rol.OPERATOR)
    await uc.agents("alberto", ["b", "a"])
    await uc.rename("alberto", "Beto")

    usuario = await uc.show("alberto")
    assert (usuario.nombre, usuario.rol, usuario.agentes) == (
        "Beto",
        Rol.OPERATOR,
        frozenset({"a", "b"}),
    )
    await uc.agents("alberto", None)
    assert (await uc.show("alberto")).agentes is None


async def test_show_y_links_de_inexistente_fallan(uc) -> None:
    with pytest.raises(UsuarioNoEncontradoError):
        await uc.show("nadie")
    with pytest.raises(UsuarioNoEncontradoError):
        await uc.links("nadie")


async def test_list_devuelve_todos(uc) -> None:
    await uc.add("alberto", operador=True)
    await uc.add("maria")

    assert [u.id for u in await uc.list()] == ["alberto", "maria"]


async def test_cero_operadores_cuenta(uc) -> None:
    assert await uc.contar_operadores() == 0
    await uc.add("alberto", operador=True)
    await uc.add("maria")
    assert await uc.contar_operadores() == 1

    # Un operador revocado deja de contar (y de ser operador).
    await uc.revoke("alberto")

    assert await uc.contar_operadores() == 0


async def test_invalidar_token_lo_deja_inservible(uc, store) -> None:
    _, token = await uc.add("alberto")

    await uc.invalidar(token)

    with pytest.raises(TokenInvalidoError):
        await store.canjear_atomico(token.sha256, "telegram", "1", "x", AHORA)


async def test_agentes_como_string_se_separan_por_coma(uc) -> None:
    """``"dev,ops"`` (string) son dos agentes, no un set de caracteres."""
    usuario, _ = await uc.add("ana", agentes="dev, ops")
    assert usuario.agentes == frozenset({"dev", "ops"})

    await uc.agents("ana", "general")
    assert (await uc.show("ana")).agentes == frozenset({"general"})


async def test_agentes_vacio_o_todos_es_todos(uc) -> None:
    await uc.add("ana", agentes=["dev"])
    valores: tuple[str | list[str] | None, ...] = (None, "", "todos", "TODOS", [])
    for valor in valores:
        await uc.agents("ana", ["dev"])
        await uc.agents("ana", valor)
        assert (await uc.show("ana")).agentes is None, valor


async def test_agentes_sin_nombres_es_error(uc) -> None:
    """``","`` o ``[" "]`` son un error de tipeo: ni "todos" ni "ninguno" en silencio."""
    await uc.add("ana")
    for valor in (",", " , ", [" "], ["dev", 3]):
        with pytest.raises(ValueError):
            await uc.agents("ana", valor)


async def test_agentes_lista_con_todos_o_valor_raro(uc) -> None:
    """``["todos"]`` también es todos; un valor no iterable es ``ValueError`` (no
    ``TypeError``), que es lo que la tool y el CLI convierten en un error limpio."""
    await uc.add("ana", agentes=["dev"])
    await uc.agents("ana", ["todos"])
    assert (await uc.show("ana")).agentes is None

    with pytest.raises(ValueError):
        await uc.agents("ana", 5)  # type: ignore[arg-type]
