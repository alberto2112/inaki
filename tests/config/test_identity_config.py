"""Tests del bloque ``identity`` de la config (TTL de tokens y límite de canjes)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from inaki.config import GlobalConfig, IdentityConfig
from inaki.config.home import get_inaki_home
from inaki.config.loader import _render_default_global_yaml


def test_defaults() -> None:
    cfg = IdentityConfig()
    assert cfg.token_ttl_invitacion_hours == 24
    assert cfg.token_ttl_autoservicio_minutes == 15
    assert cfg.canjes_fallidos_por_hora == 5
    assert cfg.db_filename == str(get_inaki_home() / "data" / "identity.db")
    assert GlobalConfig.model_fields["identity"].default_factory is IdentityConfig


def test_ttl_configurable() -> None:
    cfg = IdentityConfig(
        token_ttl_invitacion_hours=48,
        token_ttl_autoservicio_minutes=5,
        canjes_fallidos_por_hora=3,
    )
    assert cfg.token_ttl_invitacion_hours == 48
    assert cfg.token_ttl_autoservicio_minutes == 5
    assert cfg.canjes_fallidos_por_hora == 3


def test_valores_no_positivos_fallan() -> None:
    with pytest.raises(ValidationError):
        IdentityConfig(token_ttl_invitacion_hours=0)


def test_bootstrap_incluye_identity() -> None:
    assert "identity:" in _render_default_global_yaml()
