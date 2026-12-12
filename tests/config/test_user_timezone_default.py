"""``user.timezone`` se resuelve también cuando el bloque ``user:`` no está en el YAML.

Bug cazado por el camino dorado ``tests/integration/golden`` (fase 0 del refactor
modular): el validador ``_resolve_timezone`` corría sobre ``timezone: ""`` explícito
pero NO sobre el default de la clase, así que un ``global.yaml`` sin ``user:``
entregaba ``""`` al scheduler y el container moría con un ``ValueError`` de
``ZoneInfo`` sin ninguna pista de config.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

from inaki.config.schema import UserConfig


def test_default_without_user_block_resolves_valid_zone() -> None:
    cfg = UserConfig()

    assert cfg.timezone != ""
    ZoneInfo(cfg.timezone)  # no lanza: es una zona IANA real


def test_default_and_explicit_empty_resolve_same() -> None:
    assert UserConfig().timezone == UserConfig(timezone="").timezone
