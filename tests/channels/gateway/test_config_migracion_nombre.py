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
from tests.agentes_en_disco import carpeta_de_agente, escribir_agente

_GLOBAL = (
    "app: {name: Test}\n"
    "llm: {provider: groq, model: m}\n"
    "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
    "memories: {db_filename: ':memory:'}\n"
    "chat_history: {db_filename: /tmp/h.db}\n"
)
_LOGGER = "inaki.channels.gateway.config"


def _home(
    tmp_path: Path, agente: str, *, extra_global: str = "", global_base: str = _GLOBAL
) -> tuple[Path, Path, Path]:
    cfg_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    cfg_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(global_base + extra_global, encoding="utf-8")
    escribir_agente(agents_dir, "dev", {"name": "Dev", "description": "d"})
    config_yaml = carpeta_de_agente(agents_dir, "dev") / "config.yaml"
    config_yaml.write_text(agente, encoding="utf-8")
    return cfg_dir, agents_dir, config_yaml


def _leer(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_renombra_channels_y_listeners_y_carga(tmp_path: Path) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path,
        "channels:\n  android:\n    add_llm_timestamp: true\n",
        extra_global="listeners:\n  android:\n    port: 7000\n",
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _leer(config_yaml) == {"channels": {"gateway": {"add_llm_timestamp": True}}}
    assert _leer(cfg_dir / "global.yaml")["listeners"] == {"gateway": {"port": 7000}}
    global_cfg, global_raw = load_global_config(cfg_dir)
    agente = load_agent_config("dev", agents_dir, global_raw)
    assert agente is not None
    assert agente.channels["gateway"].add_llm_timestamp is True
    assert global_cfg.listeners["gateway"].port == 7000


def test_bloque_vacio_se_conserva(tmp_path: Path) -> None:
    """``channels.android: {}`` es válido: su presencia hace al agente alcanzable."""
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path, "channels:\n  telegram:\n    token: T\n  android: {}\n"
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _leer(config_yaml) == {"channels": {"telegram": {"token": "T"}, "gateway": {}}}


def test_preserva_comentarios_y_posicion(tmp_path: Path) -> None:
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

    texto = config_yaml.read_text(encoding="utf-8")
    assert "# el bot" in texto and "# la app" in texto
    assert list(_leer(config_yaml)["channels"]) == ["telegram", "gateway", "cli"]


def test_idempotente_y_loguea_una_vez_por_fichero(tmp_path: Path, caplog) -> None:
    cfg_dir, agents_dir, config_yaml = _home(tmp_path, "channels:\n  android: {}\n")

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        ensure_user_config(cfg_dir, agents_dir)
        despues = config_yaml.read_text(encoding="utf-8")
        ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == despues
    infos = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
    assert len(infos) == 1
    assert str(config_yaml) in infos[0] and "channels.gateway" in infos[0]


def test_los_dos_nombres_a_la_vez_no_elige_y_avisa(tmp_path: Path, caplog) -> None:
    contenido = "channels:\n  android: {}\n  gateway:\n    add_llm_timestamp: true\n"
    cfg_dir, agents_dir, config_yaml = _home(tmp_path, contenido)

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == contenido, "no adivina cuál vale"
    errores = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errores) == 1
    assert str(config_yaml) in errores[0] and "channels.android" in errores[0]


def test_sin_android_no_toca_el_fichero(tmp_path: Path) -> None:
    contenido = "channels:\n  gateway: {}  # intacto\n"
    cfg_dir, agents_dir, config_yaml = _home(tmp_path, contenido)

    ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == contenido


def test_channels_infused_nombra_el_canal_nuevo(tmp_path: Path) -> None:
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

    agente = _leer(config_yaml)["memories"]["consolidation"]["channels_infused"]
    assert agente == ["telegram", "gateway"]
    global_ = _leer(cfg_dir / "global.yaml")["memories"]["consolidation"]["channels_infused"]
    assert global_ == ["gateway"]


def test_destinos_del_channel_fallback(tmp_path: Path) -> None:
    cfg_dir, agents_dir, _ = _home(
        tmp_path,
        "",
        extra_global=(
            "scheduler:\n  channel_fallback:\n    default: 'android:u1'\n"
            "    overrides:\n      cli: 'android:u1/s1'\n      android: 'telegram:42'\n"
        ),
    )

    ensure_user_config(cfg_dir, agents_dir)

    fallback = _leer(cfg_dir / "global.yaml")["scheduler"]["channel_fallback"]
    assert fallback == {
        "default": "gateway:u1",
        "overrides": {"cli": "gateway:u1/s1", "gateway": "telegram:42"},
    }
