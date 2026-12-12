"""El registro de canales reserva el nombre de la identidad compartida."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from inaki.config.channels import register_channel


def test_user_channel_reserved() -> None:
    class _Model(BaseModel):
        pass

    with pytest.raises(ValueError, match="user"):
        register_channel("user", _Model)
