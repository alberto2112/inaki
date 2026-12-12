"""Jerarquía de errores de identidad."""

from __future__ import annotations

import pytest

from inaki.shared.errors import (
    RedemptionsExhaustedError,
    IdentityError,
    InakiError,
    InvalidTokenError,
    UserNotFoundError,
    UserAlreadyExistsError,
)


@pytest.mark.parametrize(
    "cls",
    [InvalidTokenError, RedemptionsExhaustedError, UserAlreadyExistsError, UserNotFoundError],
)
def test_hierarchy(cls: type[Exception]) -> None:
    assert issubclass(cls, IdentityError)
    assert issubclass(cls, InakiError)
    assert issubclass(IdentityError, InakiError)
