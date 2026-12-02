"""Config del canal Android: modelos, registro y defaults."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from inaki.channels.android.config import AndroidAgentConfig, AndroidListenerConfig
from inaki.config.channels import canal_registrado
from inaki.config.home import set_inaki_home
from inaki.shared.channel_capacidades import ConTimestamp, ConVoz


@pytest.fixture(autouse=True)
def _home(tmp_path: Path):
    set_inaki_home(tmp_path)
    yield
    set_inaki_home(None)


def test_registrado_con_modelo_global() -> None:
    reg = canal_registrado("android")
    assert reg is not None
    assert reg.modelo is AndroidAgentConfig
    assert reg.modelo_global is AndroidListenerConfig


def test_defaults_del_agente_y_capacidades() -> None:
    cfg = AndroidAgentConfig()
    assert cfg.voice_enabled is True
    assert cfg.add_llm_timestamp is False
    assert isinstance(cfg, ConVoz) and isinstance(cfg, ConTimestamp)


def test_defaults_del_listener(tmp_path: Path) -> None:
    cfg = AndroidListenerConfig()
    # 6497 es el admin, 6498 `inaki config web` y 6499 el ejemplo documentado del
    # broadcast de Telegram: el listener no choca con ninguno.
    assert (cfg.host, cfg.port) == ("127.0.0.1", 6510)
    assert cfg.max_upload_mb == 50
    assert cfg.rate_limit_per_minute == 60
    assert cfg.sse_heartbeat_seconds == 20
    assert cfg.event_retention_hours == 72
    assert cfg.ephemeral_attachment_ttl_hours == 24
    assert cfg.db_filename == str(tmp_path / "data" / "android.db")
    assert "enabled" not in AndroidListenerConfig.model_fields
    assert "public_url" not in AndroidListenerConfig.model_fields


@pytest.mark.parametrize("modelo", [AndroidAgentConfig, AndroidListenerConfig])
def test_campo_desconocido_falla(modelo: type) -> None:
    with pytest.raises(ValidationError):
        modelo(campo_inventado=1)


def test_enabled_y_public_url_no_existen() -> None:
    with pytest.raises(ValidationError):
        AndroidListenerConfig.model_validate({"enabled": True})
    with pytest.raises(ValidationError):
        AndroidListenerConfig.model_validate({"public_url": "https://x"})


def test_listeners_android_en_global_config(tmp_path: Path) -> None:
    from inaki.config.loader import load_global_config

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(
        "app: {name: Test}\n"
        "llm: {provider: groq, model: m}\n"
        "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
        "memories: {db_filename: ':memory:'}\n"
        "chat_history: {db_filename: /tmp/h.db}\n"
        "listeners:\n  android:\n    port: 7000\n",
        encoding="utf-8",
    )

    cfg, _raw = load_global_config(cfg_dir)

    bloque = cfg.listener("android", AndroidListenerConfig)
    assert bloque is not None and bloque.port == 7000


def test_listeners_android_con_campo_desconocido_aborta_la_carga(tmp_path: Path) -> None:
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
        "listeners:\n  android:\n    enabled: true\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"listeners\.android"):
        load_global_config(cfg_dir)


def test_puerto_fuera_de_rango_falla() -> None:
    with pytest.raises(ValidationError):
        AndroidListenerConfig(port=70000)
