"""Tests para _render_default_global_yaml — bootstrap del YAML inicial."""

from __future__ import annotations

import yaml

from inaki.config.loader import _render_default_global_yaml


def test_bootstrap_yaml_includes_channel_fallback_section() -> None:
    rendered = _render_default_global_yaml()
    data = yaml.safe_load(rendered)
    assert "scheduler" in data
    assert "channel_fallback" in data["scheduler"]


def test_bootstrap_yaml_channel_fallback_has_default_and_overrides() -> None:
    rendered = _render_default_global_yaml()
    data = yaml.safe_load(rendered)
    cf = data["scheduler"]["channel_fallback"]
    assert "default" in cf
    assert "overrides" in cf


def test_bootstrap_yaml_channel_fallback_default_is_none_by_default() -> None:
    rendered = _render_default_global_yaml()
    data = yaml.safe_load(rendered)
    assert data["scheduler"]["channel_fallback"]["default"] is None


def test_bootstrap_yaml_channel_fallback_overrides_is_empty_dict() -> None:
    rendered = _render_default_global_yaml()
    data = yaml.safe_load(rendered)
    assert data["scheduler"]["channel_fallback"]["overrides"] == {}


def test_bootstrap_yaml_channels_includes_thinking_indicator_false_by_default() -> None:
    """El campo `channels.thinking_indicator` debe aparecer en el bootstrap con
    default ``False`` — el bot permanece silencioso durante el thinking salvo
    que el usuario lo active explícitamente."""
    rendered = _render_default_global_yaml()
    data = yaml.safe_load(rendered)
    assert "channels" in data
    assert data["channels"]["thinking_indicator"] is False
