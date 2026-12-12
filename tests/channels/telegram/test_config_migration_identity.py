"""Migración que retira ``allowed_user_ids`` / ``operator_user_ids`` del canal Telegram.

Quién habla y quién es operador ya lo decide el vínculo de identidad (``inaki users``). Como
una clave desconocida aborta el arranque, las dos listas se quitan de TODAS las capas con
una migración en vez de dejar una instalación existente sin poder arrancar.
"""

from __future__ import annotations

import logging
from pathlib import Path

import yaml

from inaki.channels.telegram.config import migrate_telegram_identity_fields
from inaki.config import load_agent_config, load_global_config
from tests.agents_on_disk import write_agent

_GLOBAL = (
    "app: {name: Test}\n"
    "llm: {provider: groq, model: m}\n"
    "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
    "memories: {db_filename: ':memory:'}\n"
    "chat_history: {db_filename: /tmp/h.db}\n"
)

_AGENT = (
    "id: dev\n"
    "name: Dev\n"
    "description: d\n"
    "channels:\n"
    "  telegram:\n"
    "    token: T\n"
    "    allowed_user_ids: [11, 22]  # quienes hablan\n"
    "    operator_user_ids: [11]\n"
    "    allowed_chat_ids: [-100]\n"
)


def _home(tmp_path: Path) -> tuple[Path, Path]:
    cfg_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    cfg_dir.mkdir()
    agents_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(_GLOBAL, encoding="utf-8")
    (agents_dir / "dev.yaml").write_text(_AGENT, encoding="utf-8")
    return cfg_dir, agents_dir


def _tg(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["channels"]["telegram"]


def test_yaml_with_lists_loads_without_error(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path)

    migrate_telegram_identity_fields(cfg_dir, agents_dir)

    # La migración trabaja sobre el layout VIEJO (un YAML por agente): el fichero ya
    # migrado se pasa a carpeta para cargarlo con el loader actual.
    new_value = tmp_path / "agents_nuevo"
    write_agent(new_value, "dev", (agents_dir / "dev.yaml").read_text(encoding="utf-8"))
    _, global_raw = load_global_config(cfg_dir)
    agent = load_agent_config("dev", new_value, global_raw)
    assert agent is not None
    assert agent.channels["telegram"].allowed_chat_ids == [-100], "lo demás se conserva"


def test_missing_fields_after_migrating(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path)
    (cfg_dir / "global.yaml").write_text(
        _GLOBAL + "channels:\n  telegram:\n    allowed_user_ids: [5]\n", encoding="utf-8"
    )
    (agents_dir / "sub-agents").mkdir()
    (agents_dir / "sub-agents" / "s.yaml").write_text(
        "channels:\n  telegram:\n    operator_user_ids: [7]\n", encoding="utf-8"
    )

    migrate_telegram_identity_fields(cfg_dir, agents_dir)

    for path in (
        cfg_dir / "global.yaml",
        agents_dir / "dev.yaml",
        agents_dir / "sub-agents" / "s.yaml",
    ):
        tg = _tg(path)
        assert "allowed_user_ids" not in tg and "operator_user_ids" not in tg, path
    assert _tg(agents_dir / "dev.yaml")["token"] == "T"


def test_info_logs_values(tmp_path: Path, caplog) -> None:
    cfg_dir, agents_dir = _home(tmp_path)

    with caplog.at_level(logging.INFO, logger="inaki.channels.telegram.config"):
        migrate_telegram_identity_fields(cfg_dir, agents_dir)

    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1
    message = infos[0].getMessage()
    assert "allowed_user_ids" in message and "operator_user_ids" in message
    assert "11" in message and "22" in message
    assert str(agents_dir / "dev.yaml") in message


def test_idempotent(tmp_path: Path, caplog) -> None:
    cfg_dir, agents_dir = _home(tmp_path)
    migrate_telegram_identity_fields(cfg_dir, agents_dir)
    after = (agents_dir / "dev.yaml").read_text(encoding="utf-8")
    caplog.clear()  # el INFO de la primera corrida no cuenta (otro test puede dejar el logger en INFO)

    with caplog.at_level(logging.INFO, logger="inaki.channels.telegram.config"):
        migrate_telegram_identity_fields(cfg_dir, agents_dir)

    assert (agents_dir / "dev.yaml").read_text(encoding="utf-8") == after
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


def test_preserves_comments_of_what_remains(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path)
    path = agents_dir / "dev.yaml"
    path.write_text(_AGENT.replace("token: T\n", "token: T  # del bot\n"), encoding="utf-8")

    migrate_telegram_identity_fields(cfg_dir, agents_dir)

    assert "# del bot" in path.read_text(encoding="utf-8")


def test_does_not_create_users(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path)
    before = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}

    migrate_telegram_identity_fields(cfg_dir, agents_dir)

    assert {p.relative_to(tmp_path) for p in tmp_path.rglob("*")} == before
