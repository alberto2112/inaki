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
from tests.agents_on_disk import agent_dir, write_agent

_GLOBAL = (
    "app: {name: Test}\n"
    "llm: {provider: groq, model: m}\n"
    "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
    "memories: {db_filename: ':memory:'}\n"
    "chat_history: {db_filename: /tmp/h.db}\n"
    "transcription: {provider: groq, model: w}\n"
)
_LOGGER = "inaki.config.loader"


def _home(tmp_path: Path, agent: str, *, sub: bool = False) -> tuple[Path, Path, Path]:
    cfg_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    cfg_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(_GLOBAL, encoding="utf-8")
    write_agent(agents_dir, "dev", {"name": "Dev", "description": "d"}, sub=sub)
    config_yaml = agent_dir(agents_dir, "dev", sub=sub) / "config.yaml"
    config_yaml.write_text(agent, encoding="utf-8")
    return cfg_dir, agents_dir, config_yaml


def _read(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _agent(cfg_dir: Path, agents_dir: Path):
    _, global_raw = load_global_config(cfg_dir)
    agent = load_agent_config("dev", agents_dir, global_raw)
    assert agent is not None
    return agent


def test_false_in_telegram_disables_agent_transcription(tmp_path: Path) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path, "channels:\n  telegram:\n    token: T\n    voice_enabled: false\n"
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _read(config_yaml) == {
        "channels": {"telegram": {"token": "T"}},
        "transcription": {"enabled": False},
    }
    agent = _agent(cfg_dir, agents_dir)
    assert agent.transcription is not None
    assert agent.transcription.enabled is False
    assert agent.transcription.model == "w", "el resto del bloque se hereda del global"


def test_false_in_gateway_disables_agent_transcription(tmp_path: Path) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path, "channels:\n  gateway:\n    voice_enabled: false\n"
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _read(config_yaml) == {"channels": {"gateway": {}}, "transcription": {"enabled": False}}
    assert _agent(cfg_dir, agents_dir).transcription.enabled is False


def test_true_enables_agent_transcription(tmp_path: Path) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path,
        "channels:\n  telegram:\n    voice_enabled: true\n  gateway:\n    voice_enabled: true\n",
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _read(config_yaml) == {
        "channels": {"telegram": {}, "gateway": {}},
        "transcription": {"enabled": True},
    }
    agent = _agent(cfg_dir, agents_dir)
    assert agent.transcription.enabled is True
    assert agent.transcription.model == "w", "el resto del bloque se hereda del global"


def test_false_in_global_disables_global_transcription(tmp_path: Path) -> None:
    cfg_dir, agents_dir, _ = _home(tmp_path, "{}\n", sub=True)
    global_yaml = cfg_dir / "global.yaml"
    global_yaml.write_text(
        _GLOBAL + "channels:\n  telegram:\n    voice_enabled: false\n", encoding="utf-8"
    )

    ensure_user_config(cfg_dir, agents_dir)

    raw = _read(global_yaml)
    assert raw["channels"] == {"telegram": {}}
    assert raw["transcription"] == {"provider": "groq", "model": "w", "enabled": False}


def test_true_in_agent_overrides_global_false(tmp_path: Path) -> None:
    """Antes el canal del agente pisaba al global; la migración conserva ese resultado."""
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path, "channels:\n  telegram:\n    voice_enabled: true\n"
    )
    (cfg_dir / "global.yaml").write_text(
        _GLOBAL + "channels:\n  telegram:\n    voice_enabled: false\n", encoding="utf-8"
    )

    ensure_user_config(cfg_dir, agents_dir)

    assert _read(config_yaml)["transcription"] == {"enabled": True}
    assert _agent(cfg_dir, agents_dir).transcription.enabled is True


def test_adds_enabled_to_existing_block_and_preserves_comments(tmp_path: Path) -> None:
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

    text = config_yaml.read_text(encoding="utf-8")
    assert "# siempre en castellano" in text and "# del bot" in text
    assert _read(config_yaml)["transcription"] == {"language": "es", "enabled": False}


def test_different_values_in_same_file_does_not_choose_and_warns(tmp_path: Path, caplog) -> None:
    content = (
        "channels:\n  telegram:\n    voice_enabled: true\n  gateway:\n    voice_enabled: false\n"
    )
    cfg_dir, agents_dir, config_yaml = _home(tmp_path, content)

    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == content, "no adivina cuál vale"
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert str(config_yaml) in errors[0] and "transcription.enabled" in errors[0]


def test_idempotent_and_logs_once(tmp_path: Path, caplog) -> None:
    cfg_dir, agents_dir, config_yaml = _home(
        tmp_path, "channels:\n  telegram:\n    voice_enabled: false\n"
    )

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        ensure_user_config(cfg_dir, agents_dir)
        after = config_yaml.read_text(encoding="utf-8")
        ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == after
    infos = [r.getMessage() for r in caplog.records if "voice_enabled" in r.getMessage()]
    assert len(infos) == 1
    assert str(config_yaml) in infos[0] and "transcription.enabled" in infos[0]


def test_without_voice_enabled_does_not_touch_file_and_does_not_transcribe(tmp_path: Path) -> None:
    """Sin valor explícito no hay nada que trasladar: rige el default ``false``."""
    content = "channels:\n  telegram:\n    token: T  # intacto\n"
    cfg_dir, agents_dir, config_yaml = _home(tmp_path, content)

    ensure_user_config(cfg_dir, agents_dir)

    assert config_yaml.read_text(encoding="utf-8") == content
    assert _read(cfg_dir / "global.yaml")["transcription"] == {"provider": "groq", "model": "w"}
    assert _agent(cfg_dir, agents_dir).transcription.enabled is False
