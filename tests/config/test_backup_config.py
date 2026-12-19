"""``backup``: the retention block of ``global.yaml``."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from inaki.config import load_global_config
from inaki.config.schema import BackupConfig
from inaki.shared.errors import ConfigError


def _load(tmp_path: Path, yaml_text: str) -> int:
    (tmp_path / "global.yaml").write_text(yaml_text)
    global_cfg, _ = load_global_config(tmp_path)
    return global_cfg.backup.retention_days


def test_missing_or_empty_block_keeps_seven_days(tmp_path: Path) -> None:
    assert _load(tmp_path, "app: {}\n") == 7
    assert _load(tmp_path, "backup:\n") == 7


def test_zero_turns_retention_off(tmp_path: Path) -> None:
    assert _load(tmp_path, "backup:\n  retention_days: 0\n") == 0


@pytest.mark.parametrize("value", ["0", "false", "[]", "''"])
def test_a_block_that_is_not_a_mapping_fails_loudly(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match="retention_days"):
        _load(tmp_path, f"backup: {value}\n")


@pytest.mark.parametrize("days", [-1, 36501])
def test_out_of_range_days_are_rejected(days: int) -> None:
    with pytest.raises(ValidationError):
        BackupConfig(retention_days=days)
