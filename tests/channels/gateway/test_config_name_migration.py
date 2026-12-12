"""Migración de las claves ``channels.android`` / ``listeners.android`` a ``gateway``.

El canal se llamaba ``android`` aunque su API sirve a cualquier app cliente. Como una
clave desconocida aborta el arranque, el renombre viaja con una migración que reescribe
``global.yaml`` y el ``config.yaml`` de cada agente.
"""

from __future__ import annotations

import logging
from pathlib import Path

import yaml

from inaki.config import load_agent_config, load_global_config
from inaki.config.loader import ensure_user_config
from tests.agents_on_disk import agent_dir, write_agent

_GLOBAL = (
    "app: {name: Test}\n"
    "llm: {provider: groq, model: m}\n"
    "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
    "memories: {db_filename: ':memory:'}\n"
    "chat_history: {db_filename: /tmp/h.db}\n"
)
_LOGGER = "inaki.channels.gateway.config"


def _home(
    tmp_path: Path, agent: str, *, extra_global: str = "", global_base: str = _GLOBAL
) -> tuple[Path, Path, Path]:
    cfg_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    cfg_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(global_base + extra_global, encoding="utf-8")
    write_agent(agents_dir, "dev", {"name": "Dev", "description": "d"})
    config_yaml = agent_dir(agents_dir, "dev") / "config.yaml"
    config_yaml.write_text(agent, encoding="utf-8")
    return cfg_dir, agents_dir, config_yaml


def _read(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_renames_channels_and_listeners_and_load(tmp_path: Path) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path,
        "channels:\n  android:\n    add_llm_timestamp: true\n",
        extra_global="listeners:\n  android:\n    port: 7000\n",
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _read(config_yaml) == {"channels": {"gateway": {"add_llm_timestamp": True}}}
    assert _read(cfg_dir / "global.yaml")["listeners"] == {"gateway": {"port": 7000}}
    global_cfg, global_raw = load_global_config(cfg_dir)
    agent = load_agent_config("dev", agents_dir, global_raw)
    assert agent is not None
    assert agent.channels["gateway"].add_llm_timestamp is True
    assert global_cfg.listeners["gateway"].port == 7000


def test_block_empty_keeps(tmp_path: Path) -> None:
    """``channels.android: {}`` es válido: su presencia hace al agente alcanzable."""
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path, "channels:\n  telegram:\n    token: T\n  android: {}\n"
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _read(config_yaml) == {"channels": {"telegram": {"token": "T"}, "gateway": {}}}


def test_preserves_comments_and_position(tmp_path: Path) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path,
        "channels:\n"
        "  telegram:  # el bot\n"
        "    token: T\n"
        "  android:  # la app\n"
        "    add_llm_timestamp: false\n"
        "  cli: {}\n",
    )

    ensure_user_config(cfg_dir, agents_dir)

    text = config_yaml.read_text(encoding="utf-8")
    assert "# el bot" in text and "# la app" in text
    assert list(_read(config_yaml)["channels"]) == ["telegram", "gateway", "cli"]


def test_idempotent_and_logs_time_per_file(tmp_path: Path, caplog) -> None:
    cfg_dir, agents_dir, config_yaml = _home(tmp_path, "channels:\n  android: {}\n")

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        ensure_user_config(cfg_dir, agents_dir)
        after = config_yaml.read_text(encoding="utf-8")
        ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == after
    infos = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
    assert len(infos) == 1
    assert str(config_yaml) in infos[0] and "channels.gateway" in infos[0]


def test_both_names_at_once_does_not_choose_and_warns(tmp_path: Path, caplog) -> None:
    content = "channels:\n  android: {}\n  gateway:\n    add_llm_timestamp: true\n"
    cfg_dir, agents_dir, config_yaml = _home(tmp_path, content)

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == content, "no adivina cuál vale"
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert str(config_yaml) in errors[0] and "channels.android" in errors[0]


def test_without_android_does_not_touch_file(tmp_path: Path) -> None:
    content = "channels:\n  gateway: {}  # intacto\n"
    cfg_dir, agents_dir, config_yaml = _home(tmp_path, content)

    ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == content


def test_channels_infused_names_channel_new(tmp_path: Path) -> None:
    """La lista de canales a consolidar guarda NOMBRES de canal: también se renombra."""
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path,
        "memories:\n  consolidation:\n    channels_infused: [telegram, android]\n",
        global_base=_GLOBAL.replace(
            "memories: {db_filename: ':memory:'}\n",
            "memories:\n  db_filename: ':memory:'\n  consolidation:\n"
            "    channels_infused: [android]\n",
        ),
    )

    ensure_user_config(cfg_dir, agents_dir)

    agent = _read(config_yaml)["memories"]["consolidation"]["channels_infused"]
    assert agent == ["telegram", "gateway"]
    global_ = _read(cfg_dir / "global.yaml")["memories"]["consolidation"]["channels_infused"]
    assert global_ == ["gateway"]


def test_destinations_channel_fallback(tmp_path: Path) -> None:
    cfg_dir, agents_dir, _ = _home(
        tmp_path,
        "",
        extra_global=(
            "scheduler:\n  channel_fallback:\n    default: 'android:u1'\n"
            "    overrides:\n      cli: 'android:u1/s1'\n      android: 'telegram:42'\n"
        ),
    )

    ensure_user_config(cfg_dir, agents_dir)

    fallback = _read(cfg_dir / "global.yaml")["scheduler"]["channel_fallback"]
    assert fallback == {
        "default": "gateway:u1",
        "overrides": {"cli": "gateway:u1/s1", "gateway": "telegram:42"},
    }
