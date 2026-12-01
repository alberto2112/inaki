"""Jerarquía de errores de identidad."""

from __future__ import annotations

import pytest

from inaki.shared.errors import (
    CanjesAgotadosError,
    IdentityError,
    InakiError,
    TokenInvalidoError,
    UsuarioNoEncontradoError,
    UsuarioYaExisteError,
)


@pytest.mark.parametrize(
    "cls",
    [TokenInvalidoError, CanjesAgotadosError, UsuarioYaExisteError, UsuarioNoEncontradoError],
)
def test_jerarquia(cls: type[Exception]) -> None:
    assert issubclass(cls, IdentityError)
    assert issubclass(cls, InakiError)
    assert issubclass(IdentityError, InakiError)
