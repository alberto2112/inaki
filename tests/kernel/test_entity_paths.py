"""Carpeta de entidad dentro de la carpeta del agente (``user-data-layout``).

Una sola función decide dónde vive lo que un agente sabe de una persona o un
grupo: la usan el lector de la memoria caliente, ``{{MEMORY.HOT_FILE}}``, el
digest, su regenerador y el reetiquetado.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from inaki.kernel.domain.entity_paths import (
    channel_instructions_path,
    digest_path,
    entity_dir,
    hot_file_path,
)
from inaki.shared.identity import IdentityScope


def test_a_linked_user_lives_under_people(tmp_path: Path) -> None:
    scope = IdentityScope("user", "alberto")

    assert entity_dir(tmp_path, scope) == tmp_path / "people" / "alberto"
    assert hot_file_path(tmp_path, scope) == tmp_path / "people" / "alberto" / "hot.md"
    assert digest_path(tmp_path, scope) == tmp_path / "people" / "alberto" / "digest.md"


def test_any_other_identity_lives_under_groups_by_channel(tmp_path: Path) -> None:
    scope = IdentityScope("telegram", "-1001582404077")

    assert entity_dir(tmp_path, scope) == tmp_path / "groups" / "telegram" / "-1001582404077"
    assert (
        hot_file_path(tmp_path, scope)
        == tmp_path / "groups" / "telegram" / "-1001582404077" / "hot.md"
    )


@pytest.mark.parametrize(
    "scope",
    [
        None,
        IdentityScope("", ""),
        IdentityScope("telegram", ""),
        IdentityScope("", "42"),
        IdentityScope("user", ""),
    ],
)
def test_a_scope_without_channel_or_chat_has_no_entity_dir(
    tmp_path: Path, scope: IdentityScope | None
) -> None:
    assert entity_dir(tmp_path, scope) is None
    assert hot_file_path(tmp_path, scope) is None
    assert digest_path(tmp_path, scope) is None


def test_without_agent_dir_there_is_no_entity_dir() -> None:
    """Un sub-agente (o un test que no la pasa) no tiene carpeta de entidad."""
    assert entity_dir("", IdentityScope("user", "alberto")) is None


@pytest.mark.parametrize(
    "scope",
    [
        IdentityScope("user", "../otro"),
        IdentityScope("user", "a/b"),
        IdentityScope("user", "a\\b"),
        IdentityScope("user", ".."),
        IdentityScope("user", "."),
        IdentityScope("../x", "1"),
        IdentityScope("tele/gram", "1"),
    ],
)
def test_a_component_that_escapes_the_folder_is_rejected(
    tmp_path: Path, scope: IdentityScope
) -> None:
    assert entity_dir(tmp_path, scope) is None


def test_channel_instructions_live_in_the_agent_channels_folder(tmp_path: Path) -> None:
    assert channel_instructions_path(tmp_path, "telegram") == tmp_path / "channels" / "telegram.md"


@pytest.mark.parametrize("channel_type", ["", "..", "a/b", None])
def test_channel_instructions_reject_unsafe_or_empty_channel(
    tmp_path: Path, channel_type: str | None
) -> None:
    assert channel_instructions_path(tmp_path, channel_type) is None
    assert channel_instructions_path("", "telegram") is None
