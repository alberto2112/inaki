"""Tests para ChannelFallbackConfig y su integración con SchedulerConfig."""

from __future__ import annotations

from inaki.config import ChannelFallbackConfig, SchedulerConfig


def test_channel_fallback_default_without_entries() -> None:
    cfg = ChannelFallbackConfig()
    assert cfg.default is None
    assert cfg.overrides == {}


def test_channel_fallback_with_default_string() -> None:
    cfg = ChannelFallbackConfig(default="file:///tmp/out.log")
    assert cfg.default == "file:///tmp/out.log"
    assert cfg.overrides == {}


def test_channel_fallback_with_overrides() -> None:
    cfg = ChannelFallbackConfig(overrides={"cli": "telegram:123", "rest": "null:"})
    assert cfg.default is None
    assert cfg.overrides == {"cli": "telegram:123", "rest": "null:"}


def test_channel_fallback_default_and_overrides_together() -> None:
    cfg = ChannelFallbackConfig(
        default="null:",
        overrides={"cli": "telegram:999"},
    )
    assert cfg.default == "null:"
    assert cfg.overrides == {"cli": "telegram:999"}


def test_scheduler_config_exposes_channel_fallback_default() -> None:
    scfg = SchedulerConfig()
    assert isinstance(scfg.channel_fallback, ChannelFallbackConfig)
    assert scfg.channel_fallback.default is None
    assert scfg.channel_fallback.overrides == {}


def test_scheduler_config_accepts_custom_channel_fallback() -> None:
    scfg = SchedulerConfig(
        channel_fallback=ChannelFallbackConfig(
            default="file:///var/log/x.log",
            overrides={"daemon": "null:"},
        )
    )
    assert scfg.channel_fallback.default == "file:///var/log/x.log"
    assert scfg.channel_fallback.overrides == {"daemon": "null:"}


def test_scheduler_config_accepts_nested_yaml_like_dict() -> None:
    """Simula cómo pydantic recibe el dict tras el merge de YAMLs."""
    # Dict nested explícitamente — el **kwargs hacia pydantic mezcla tipos
    # heterogéneos (str, dict) y mypy infiere dict[str, Collection[str]]
    # que no encaja con la firma tipada de SchedulerConfig.
    scfg = SchedulerConfig(
        **{  # type: ignore[arg-type]
            "channel_fallback": {
                "default": "file:///tmp/x.log",
                "overrides": {"cli": "telegram:42"},
            }
        }
    )
    assert scfg.channel_fallback.default == "file:///tmp/x.log"
    assert scfg.channel_fallback.overrides == {"cli": "telegram:42"}
