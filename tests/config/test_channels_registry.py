"""El registro de canales reserva el nombre de la identidad compartida."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from inaki.config.channels import registrar_canal


def test_canal_user_reservado() -> None:
    class _Modelo(BaseModel):
        pass

    with pytest.raises(ValueError, match="user"):
        registrar_canal("user", _Modelo)
