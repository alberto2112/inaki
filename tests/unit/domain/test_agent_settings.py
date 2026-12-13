"""Tests de los settings VOs de core — lógica de digest scope y keep_last.

Esta lógica vivía en ``infrastructure/config.py`` (``MemoriesConfig``) y se movió
a ``core/domain/value_objects/agent_settings.py`` junto con el refactor purista:
los use cases reciben settings VOs en lugar del ``AgentConfig`` completo.
"""

from __future__ import annotations

from pathlib import Path

from inaki.kernel.domain.agent_settings import (
    KEEP_LAST_MESSAGES_FALLBACK,
    ConsolidationSettings,
    MemorySettings,
)
from inaki.shared.identity import IdentityScope

# ---------------------------------------------------------------------------
# MemorySettings.digest_file — carpeta de entidad del agente
# ---------------------------------------------------------------------------


def test_digest_file_lives_in_the_entity_folder_of_the_agent(tmp_path: Path) -> None:
    settings = MemorySettings(agent_dir=str(tmp_path))
    assert settings.digest_file(IdentityScope("user", "alberto")) == (
        tmp_path / "people" / "alberto" / "digest.md"
    )
    assert settings.digest_file(IdentityScope("telegram", "-1001")) == (
        tmp_path / "groups" / "telegram" / "-1001" / "digest.md"
    )


def test_digest_file_is_none_without_agent_dir_or_scope(tmp_path: Path) -> None:
    assert MemorySettings().digest_file(IdentityScope("user", "alberto")) is None
    assert MemorySettings(agent_dir=str(tmp_path)).digest_file(IdentityScope("", "")) is None
    assert MemorySettings(agent_dir=str(tmp_path)).digest_file(None) is None


# ---------------------------------------------------------------------------
# MemorySettings.resolved_keep_last_messages — sentinel 0 → fallback
# ---------------------------------------------------------------------------


def test_keep_last_messages_default_is_zero_sentinel() -> None:
    settings = MemorySettings()
    assert settings.consolidation.keep_last_messages == 0
    assert settings.consolidation.resolved_keep_last_messages() == KEEP_LAST_MESSAGES_FALLBACK


def test_keep_last_messages_explicit_value_respected() -> None:
    settings = MemorySettings(consolidation=ConsolidationSettings(keep_last_messages=50))
    assert settings.consolidation.resolved_keep_last_messages() == 50


def test_keep_last_messages_negative_treated_as_sentinel() -> None:
    settings = MemorySettings(consolidation=ConsolidationSettings(keep_last_messages=-1))
    assert settings.consolidation.resolved_keep_last_messages() == KEEP_LAST_MESSAGES_FALLBACK
