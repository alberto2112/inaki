"""Tests de ``infrastructure/home.py`` — resolución del home de instancia.

Cubre los tres niveles de precedencia (override explícito → env ``INAKI_HOME`` →
default ``~/.inaki``), el reset del override y la expansión de ``~``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from inaki.config.home import get_inaki_home, set_inaki_home


@pytest.fixture(autouse=True)
def _reset_home_override():
    """El override es global de proceso: lo limpiamos antes y después de cada test
    para que no se filtre estado entre casos."""
    set_inaki_home(None)
    yield
    set_inaki_home(None)


def test_default_without_override_or_env(monkeypatch):
    monkeypatch.delenv("INAKI_HOME", raising=False)
    assert get_inaki_home() == Path.home() / ".inaki"


def test_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("INAKI_HOME", str(tmp_path))
    assert get_inaki_home() == tmp_path


def test_explicit_override_wins_over_env(monkeypatch, tmp_path):
    from_env = tmp_path / "desde_env"
    explicit = tmp_path / "explicito"
    monkeypatch.setenv("INAKI_HOME", str(from_env))
    set_inaki_home(explicit)
    assert get_inaki_home() == explicit


def test_set_none_clears_override(monkeypatch, tmp_path):
    monkeypatch.delenv("INAKI_HOME", raising=False)
    set_inaki_home(tmp_path)
    assert get_inaki_home() == tmp_path
    set_inaki_home(None)
    assert get_inaki_home() == Path.home() / ".inaki"


def test_expanduser_in_override(monkeypatch):
    monkeypatch.delenv("INAKI_HOME", raising=False)
    set_inaki_home("~/mi-home-custom")
    assert get_inaki_home() == Path.home() / "mi-home-custom"


def test_runtimepath_validator_reanchors_with_home(tmp_path, monkeypatch):
    """El BeforeValidator de RuntimePath ancla contra get_inaki_home() en runtime:
    un config construido FRESCO tras set_inaki_home cae bajo el nuevo home."""
    monkeypatch.delenv("INAKI_HOME", raising=False)
    set_inaki_home(tmp_path)
    from inaki.config import schema as cs

    assert cs.SchedulerConfig().db_filename == str(tmp_path / "data/scheduler.db")
    assert cs.MemoriesConfig().db_filename == str(tmp_path / "data/inaki.db")


def test_eager_defaults_with_runtimepath_use_default_factory():
    """Guard anti-regresión del 'trap de import-time': los configs con RuntimePath
    usados como default de GlobalConfig DEBEN declararse con default_factory (no
    `= XConfig()`), o `--home` no relocalizaría sus DBs si faltan del YAML."""
    from inaki.config import schema as cs

    for field in ("scheduler", "knowledge"):
        fld = cs.GlobalConfig.model_fields[field]
        assert fld.default_factory is not None, (
            f"GlobalConfig.{field} debe usar default_factory (ver trap de import-time)"
        )
