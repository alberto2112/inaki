"""Config del canal gateway: modelos, registro y defaults."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from inaki.channels.gateway.config import GatewayAgentConfig, GatewayListenerConfig
from inaki.config.channels import registered_channel
from inaki.config.home import set_inaki_home
from inaki.shared.channel_capabilities import WithTimestamp


@pytest.fixture(autouse=True)
def _home(tmp_path: Path):
    set_inaki_home(tmp_path)
    yield
    set_inaki_home(None)


def test_registered_with_model_global() -> None:
    reg = registered_channel("gateway")
    assert reg is not None
    assert reg.model is GatewayAgentConfig
    assert reg.global_model is GatewayListenerConfig


def test_defaults_agent_and_capabilities() -> None:
    cfg = GatewayAgentConfig()
    assert cfg.add_llm_timestamp is False
    assert isinstance(cfg, WithTimestamp)


def test_defaults_listener(tmp_path: Path) -> None:
    cfg = GatewayListenerConfig()
    # 6497 es el admin, 6498 `inaki config web` y 6499 el ejemplo documentado del
    # broadcast de Telegram: el listener no choca con ninguno.
    assert (cfg.host, cfg.port) == ("127.0.0.1", 6510)
    assert cfg.max_upload_mb == 50
    assert cfg.max_agent_file_mb == 150
    assert cfg.rate_limit_per_minute == 60
    assert cfg.sse_heartbeat_seconds == 20
    assert cfg.event_retention_hours == 72
    assert cfg.ephemeral_attachment_ttl_hours == 24
    assert cfg.db_filename == str(tmp_path / "data" / "gateway.db")
    assert "enabled" not in GatewayListenerConfig.model_fields
    assert "public_url" not in GatewayListenerConfig.model_fields


@pytest.mark.parametrize("model", [GatewayAgentConfig, GatewayListenerConfig])
def test_field_unknown_fails(model: type) -> None:
    with pytest.raises(ValidationError):
        model(campo_inventado=1)


def test_enabled_and_public_url_do_not_exist() -> None:
    with pytest.raises(ValidationError):
        GatewayListenerConfig.model_validate({"enabled": True})
    with pytest.raises(ValidationError):
        GatewayListenerConfig.model_validate({"public_url": "https://x"})


def test_listeners_gateway_en_global_config(tmp_path: Path) -> None:
    from inaki.config.loader import load_global_config

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(
        "app: {name: Test}\n"
        "llm: {provider: groq, model: m}\n"
        "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
        "memories: {db_filename: ':memory:'}\n"
        "chat_history: {db_filename: /tmp/h.db}\n"
        "listeners:\n  gateway:\n    port: 7000\n",
        encoding="utf-8",
    )

    cfg, _raw = load_global_config(cfg_dir)

    block = cfg.listener("gateway", GatewayListenerConfig)
    assert block is not None and block.port == 7000


def test_listeners_gateway_with_field_unknown_abort_load(tmp_path: Path) -> None:
    from inaki.config.loader import load_global_config
    from inaki.shared.errors import ConfigError

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(
        "app: {name: Test}\n"
        "llm: {provider: groq, model: m}\n"
        "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
        "memories: {db_filename: ':memory:'}\n"
        "chat_history: {db_filename: /tmp/h.db}\n"
        "listeners:\n  gateway:\n    enabled: true\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"listeners\.gateway"):
        load_global_config(cfg_dir)


def test_port_outside_range_fails() -> None:
    with pytest.raises(ValidationError):
        GatewayListenerConfig(port=70000)


def test_max_agent_file_mb_must_be_positive() -> None:
    assert GatewayListenerConfig(max_agent_file_mb=8).max_agent_file_mb == 8
    with pytest.raises(ValidationError):
        GatewayListenerConfig(max_agent_file_mb=0)
