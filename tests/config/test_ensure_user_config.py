"""Tests para `ensure_user_config()` y el render del template."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
import yaml

from inaki.config import ensure_user_config
from inaki.config.loader import _render_default_global_yaml


def test_first_run_creates_all_artifacts(tmp_path: Path) -> None:
    config_dir = tmp_path / ".inaki" / "config"
    agents_dir = tmp_path / ".inaki" / "agents"

    ensure_user_config(config_dir, agents_dir)

    assert config_dir.is_dir()
    assert agents_dir.is_dir()
    assert (config_dir / "global.yaml").is_file()
    # La capa de secrets fue erradicada: global.yaml es la única capa global y
    # contiene las credenciales, por eso nace con permisos 600.
    assert not (config_dir / "global.secrets.yaml").exists()
    assert stat.S_IMODE((config_dir / "global.yaml").stat().st_mode) == 0o600


def test_is_idempotent(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    agents_dir = tmp_path / "agents"

    ensure_user_config(config_dir, agents_dir)

    global_yaml = config_dir / "global.yaml"
    # Ya migrado (``app.data_dir`` presente): ninguna migración tiene nada que hacer.
    edited = "app:\n  data_dir: data\nuser: edited\n"
    global_yaml.write_text(edited, encoding="utf-8")

    ensure_user_config(config_dir, agents_dir)

    assert global_yaml.read_text(encoding="utf-8") == edited


def test_agents_dir_created_with_empty_main_and_sub(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    agents_dir = tmp_path / "agents"

    ensure_user_config(config_dir, agents_dir)

    assert sorted(p.name for p in agents_dir.iterdir()) == ["main", "sub"]
    assert list((agents_dir / "main").iterdir()) == []
    assert list((agents_dir / "sub").iterdir()) == []


def test_permission_error_re_raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(self: Path, *args: object, **kwargs: object) -> None:
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(Path, "mkdir", _boom)

    with pytest.raises(PermissionError):
        ensure_user_config(tmp_path / "config", tmp_path / "agents")


def test_render_default_global_yaml_is_parseable() -> None:
    rendered = _render_default_global_yaml()

    parsed = yaml.safe_load(rendered)

    assert isinstance(parsed, dict)
    for key in (
        "app",
        "llm",
        "embedding",
        "memories",
        "chat_history",
        "skills",
        "tools",
        "scheduler",
        "workspace",
    ):
        assert key in parsed, f"missing top-level key: {key}"


def test_render_default_global_yaml_excludes_api_keys() -> None:
    rendered = _render_default_global_yaml()
    parsed = yaml.safe_load(rendered)

    assert "api_key" not in parsed["llm"]
    assert "api_key" not in parsed["embedding"]


def test_render_default_global_yaml_has_header() -> None:
    rendered = _render_default_global_yaml()

    assert rendered.startswith("#")
    assert "Inaki" in rendered
