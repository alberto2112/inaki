"""Migración ``channels.<canal>.voice_enabled`` → ``transcription.enabled``.

El interruptor de la transcripción vivía en cada canal y se mudó al bloque
``transcription`` del agente, en línea con ``photos.enabled`` y
``knowledge.enabled``. Como una clave desconocida aborta el arranque, la migración
quita el campo de los canales y, si estaba en ``false``, apaga la transcripción en el
mismo fichero.
Como ``transcription.enabled`` vale ``false`` por defecto, el valor explícito de
``voice_enabled`` (``true`` o ``false``) se copia tal cual a ``transcription.enabled``.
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
    "transcription: {provider: groq, model: w}\n"
)
_LOGGER = "inaki.config.loader"


def _home(tmp_path: Path, agente: str, *, sub: bool = False) -> tuple[Path, Path, Path]:
    cfg_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    cfg_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(_GLOBAL, encoding="utf-8")
    escribir_agente(agents_dir, "dev", {"name": "Dev", "description": "d"}, sub=sub)
    config_yaml = carpeta_de_agente(agents_dir, "dev", sub=sub) / "config.yaml"
    config_yaml.write_text(agente, encoding="utf-8")
    return cfg_dir, agents_dir, config_yaml


def _leer(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _agente(cfg_dir: Path, agents_dir: Path):
    _, global_raw = load_global_config(cfg_dir)
    agente = load_agent_config("dev", agents_dir, global_raw)
    assert agente is not None
    return agente


def test_false_en_telegram_apaga_la_transcripcion_del_agente(tmp_path: Path) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path, "channels:\n  telegram:\n    token: T\n    voice_enabled: false\n"
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _leer(config_yaml) == {
        "channels": {"telegram": {"token": "T"}},
        "transcription": {"enabled": False},
    }
    agente = _agente(cfg_dir, agents_dir)
    assert agente.transcription is not None
    assert agente.transcription.enabled is False
    assert agente.transcription.model == "w", "el resto del bloque se hereda del global"


def test_false_en_android_apaga_la_transcripcion_del_agente(tmp_path: Path) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path, "channels:\n  android:\n    voice_enabled: false\n"
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _leer(config_yaml) == {"channels": {"android": {}}, "transcription": {"enabled": False}}
    assert _agente(cfg_dir, agents_dir).transcription.enabled is False


def test_true_enciende_la_transcripcion_del_agente(tmp_path: Path) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path,
        "channels:\n  telegram:\n    voice_enabled: true\n  android:\n    voice_enabled: true\n",
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _leer(config_yaml) == {
        "channels": {"telegram": {}, "android": {}},
        "transcription": {"enabled": True},
    }
    agente = _agente(cfg_dir, agents_dir)
    assert agente.transcription.enabled is True
    assert agente.transcription.model == "w", "el resto del bloque se hereda del global"


def test_false_en_global_apaga_la_transcripcion_global(tmp_path: Path) -> None:
    cfg_dir, agents_dir, _ = _home(tmp_path, "{}\n", sub=True)
    global_yaml = cfg_dir / "global.yaml"
    global_yaml.write_text(
        _GLOBAL + "channels:\n  telegram:\n    voice_enabled: false\n", encoding="utf-8"
    )

    ensure_user_config(cfg_dir, agents_dir)

    raw = _leer(global_yaml)
    assert raw["channels"] == {"telegram": {}}
    assert raw["transcription"] == {"provider": "groq", "model": "w", "enabled": False}


def test_true_en_el_agente_pisa_un_false_del_global(tmp_path: Path) -> None:
    """Antes el canal del agente pisaba al global; la migración conserva ese resultado."""
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path, "channels:\n  telegram:\n    voice_enabled: true\n"
    )
    (cfg_dir / "global.yaml").write_text(
        _GLOBAL + "channels:\n  telegram:\n    voice_enabled: false\n", encoding="utf-8"
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _leer(config_yaml)["transcription"] == {"enabled": True}
    assert _agente(cfg_dir, agents_dir).transcription.enabled is True


def test_agrega_enabled_al_bloque_existente_y_preserva_comentarios(tmp_path: Path) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path,
        "transcription:\n"
        "  language: es  # siempre en castellano\n"
        "channels:\n"
        "  telegram:\n"
        "    token: T  # del bot\n"
        "    voice_enabled: false\n",
    )

    ensure_user_config(cfg_dir, agents_dir)

    texto = config_yaml.read_text(encoding="utf-8")
    assert "# siempre en castellano" in texto and "# del bot" in texto
    assert _leer(config_yaml)["transcription"] == {"language": "es", "enabled": False}


def test_valores_distintos_en_un_mismo_fichero_no_elige_y_avisa(tmp_path: Path, caplog) -> None:
    contenido = (
        "channels:\n  telegram:\n    voice_enabled: true\n  android:\n    voice_enabled: false\n"
    )
    cfg_dir, agents_dir, config_yaml = _home(tmp_path, contenido)

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == contenido, "no adivina cuál vale"
    errores = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errores) == 1
    assert str(config_yaml) in errores[0] and "transcription.enabled" in errores[0]


def test_idempotente_y_loguea_una_vez(tmp_path: Path, caplog) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path, "channels:\n  telegram:\n    voice_enabled: false\n"
    )

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        ensure_user_config(cfg_dir, agents_dir)
        despues = config_yaml.read_text(encoding="utf-8")
        ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == despues
    infos = [r.getMessage() for r in caplog.records if "voice_enabled" in r.getMessage()]
    assert len(infos) == 1
    assert str(config_yaml) in infos[0] and "transcription.enabled" in infos[0]


def test_sin_voice_enabled_no_toca_el_fichero_y_no_transcribe(tmp_path: Path) -> None:
    """Sin valor explícito no hay nada que trasladar: rige el default ``false``."""
    contenido = "channels:\n  telegram:\n    token: T  # intacto\n"
    cfg_dir, agents_dir, config_yaml = _home(tmp_path, contenido)

    ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == contenido
    assert _leer(cfg_dir / "global.yaml")["transcription"] == {"provider": "groq", "model": "w"}
    assert _agente(cfg_dir, agents_dir).transcription.enabled is False
