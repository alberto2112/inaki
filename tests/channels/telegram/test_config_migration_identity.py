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
from tests.agentes_en_disco import escribir_agente

_GLOBAL = (
    "app: {name: Test}\n"
    "llm: {provider: groq, model: m}\n"
    "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
    "memories: {db_filename: ':memory:'}\n"
    "chat_history: {db_filename: /tmp/h.db}\n"
)

_AGENTE = (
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
    (agents_dir / "dev.yaml").write_text(_AGENTE, encoding="utf-8")
    return cfg_dir, agents_dir


def _tg(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["channels"]["telegram"]


def test_yaml_con_listas_carga_sin_error(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path)

    migrate_telegram_identity_fields(cfg_dir, agents_dir)

    # La migración trabaja sobre el layout VIEJO (un YAML por agente): el fichero ya
    # migrado se pasa a carpeta para cargarlo con el loader actual.
    nuevo = tmp_path / "agents_nuevo"
    escribir_agente(nuevo, "dev", (agents_dir / "dev.yaml").read_text(encoding="utf-8"))
    _, global_raw = load_global_config(cfg_dir)
    agente = load_agent_config("dev", nuevo, global_raw)
    assert agente is not None
    assert agente.channels["telegram"].allowed_chat_ids == [-100], "lo demás se conserva"


def test_campos_ausentes_tras_migrar(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path)
    (cfg_dir / "global.yaml").write_text(
        _GLOBAL + "channels:\n  telegram:\n    allowed_user_ids: [5]\n", encoding="utf-8"
    )
    (agents_dir / "sub-agents").mkdir()
    (agents_dir / "sub-agents" / "s.yaml").write_text(
        "channels:\n  telegram:\n    operator_user_ids: [7]\n", encoding="utf-8"
    )

    migrate_telegram_identity_fields(cfg_dir, agents_dir)

    for ruta in (
        cfg_dir / "global.yaml",
        agents_dir / "dev.yaml",
        agents_dir / "sub-agents" / "s.yaml",
    ):
        tg = _tg(ruta)
        assert "allowed_user_ids" not in tg and "operator_user_ids" not in tg, ruta
    assert _tg(agents_dir / "dev.yaml")["token"] == "T"


def test_info_loguea_valores(tmp_path: Path, caplog) -> None:
    cfg_dir, agents_dir = _home(tmp_path)

    with caplog.at_level(logging.INFO, logger="inaki.channels.telegram.config"):
        migrate_telegram_identity_fields(cfg_dir, agents_dir)

    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1
    mensaje = infos[0].getMessage()
    assert "allowed_user_ids" in mensaje and "operator_user_ids" in mensaje
    assert "11" in mensaje and "22" in mensaje
    assert str(agents_dir / "dev.yaml") in mensaje


def test_idempotente(tmp_path: Path, caplog) -> None:
    cfg_dir, agents_dir = _home(tmp_path)
    migrate_telegram_identity_fields(cfg_dir, agents_dir)
    despues = (agents_dir / "dev.yaml").read_text(encoding="utf-8")
    caplog.clear()  # el INFO de la primera corrida no cuenta (otro test puede dejar el logger en INFO)

    with caplog.at_level(logging.INFO, logger="inaki.channels.telegram.config"):
        migrate_telegram_identity_fields(cfg_dir, agents_dir)

    assert (agents_dir / "dev.yaml").read_text(encoding="utf-8") == despues
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


def test_preserva_comentarios_de_lo_que_queda(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path)
    ruta = agents_dir / "dev.yaml"
    ruta.write_text(_AGENTE.replace("token: T\n", "token: T  # del bot\n"), encoding="utf-8")

    migrate_telegram_identity_fields(cfg_dir, agents_dir)

    assert "# del bot" in ruta.read_text(encoding="utf-8")


def test_no_crea_usuarios(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path)
    antes = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}

    migrate_telegram_identity_fields(cfg_dir, agents_dir)

    assert {p.relative_to(tmp_path) for p in tmp_path.rglob("*")} == antes
