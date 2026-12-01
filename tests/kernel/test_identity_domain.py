"""Dominio de identidad del kernel: Rol y UsuarioResuelto."""

from __future__ import annotations

from inaki.kernel.domain.identity import Rol, UsuarioResuelto


def test_rol_valores() -> None:
    assert Rol.OPERADOR == "operador"
    assert Rol.INVITADO == "invitado"
    assert {r.value for r in Rol} == {"operador", "invitado"}


def test_usuario_resuelto_expone_id_y_nombre() -> None:
    u = UsuarioResuelto(usuario_id="ana", nombre="Ana", rol=Rol.INVITADO)
    assert u.usuario_id == "ana"
    assert u.nombre == "Ana"
    assert u.rol is Rol.INVITADO
    assert u.agentes is None


def test_permite_none_es_todos() -> None:
    u = UsuarioResuelto(usuario_id="ana", nombre="Ana", rol=Rol.INVITADO, agentes=None)
    assert u.permite("cualquiera") is True


def test_permite_lista() -> None:
    u = UsuarioResuelto(usuario_id="ana", nombre="Ana", rol=Rol.INVITADO, agentes=("dev",))
    assert u.permite("dev") is True
    assert u.permite("otro") is False
