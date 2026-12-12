"""Tests de la migración one-shot que mueve la política de respuesta en grupos
de ``channels.telegram.broadcast`` a ``channels.telegram.groups``."""

from __future__ import annotations

from pathlib import Path

import yaml

from inaki.channels.telegram.config import migrate_telegram_group_fields

# Caso típico: cliente broadcast (remote+auth) con política de respuesta mezclada.
_GLOBAL_WITH_MIX = """\
channels:
  telegram:
    token: "TOKEN"  # comentario del operador
    groups:
      min_delay_response: 9.5
      reactions: true
    broadcast:
      behavior: autonomous
      bot_username: "anacleto_ia_bot"
      rate_limiter: 1
      rate_limiter_window: 65
      remote:
        host: "192.168.1.50:6499"
        auth: "shared-secret"
"""


def _tg(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["channels"]["telegram"]


def test_moves_policy_to_groups_and_keeps_transport(tmp_path: Path):
    (tmp_path / "global.yaml").write_text(_GLOBAL_WITH_MIX, encoding="utf-8")

    migrate_telegram_group_fields(tmp_path, tmp_path / "agents")

    tg = _tg(tmp_path / "global.yaml")
    # Los 4 campos de comportamiento aterrizaron en groups (junto a los que ya estaban).
    assert tg["groups"]["behavior"] == "autonomous"
    assert tg["groups"]["bot_username"] == "anacleto_ia_bot"
    assert tg["groups"]["rate_limiter"] == 1
    assert tg["groups"]["rate_limiter_window"] == 65
    assert tg["groups"]["min_delay_response"] == 9.5
    assert tg["groups"]["reactions"] is True
    # El transporte TCP queda intacto en broadcast; sin restos de comportamiento.
    assert tg["broadcast"] == {"remote": {"host": "192.168.1.50:6499", "auth": "shared-secret"}}


def test_creates_groups_if_missing(tmp_path: Path):
    (tmp_path / "global.yaml").write_text(
        "channels:\n"
        "  telegram:\n"
        "    broadcast:\n"
        "      port: 6499\n"
        "      auth: secret\n"
        "      behavior: mention\n"
        "      bot_username: bot\n",
        encoding="utf-8",
    )

    migrate_telegram_group_fields(tmp_path, tmp_path / "agents")

    tg = _tg(tmp_path / "global.yaml")
    assert tg["groups"] == {"behavior": "mention", "bot_username": "bot"}
    assert tg["broadcast"] == {"port": 6499, "auth": "secret"}


def test_broadcast_without_transport_is_removed(tmp_path: Path):
    """Un broadcast que solo tenía comportamiento queda vacío → se borra el bloque
    (no debe disparar el validador port-XOR-remote)."""
    (tmp_path / "global.yaml").write_text(
        "channels:\n  telegram:\n    broadcast:\n      behavior: mention\n      bot_username: bot\n",
        encoding="utf-8",
    )

    migrate_telegram_group_fields(tmp_path, tmp_path / "agents")

    tg = _tg(tmp_path / "global.yaml")
    assert "broadcast" not in tg
    assert tg["groups"] == {"behavior": "mention", "bot_username": "bot"}


def test_groups_wins_on_conflict(tmp_path: Path):
    (tmp_path / "global.yaml").write_text(
        "channels:\n"
        "  telegram:\n"
        "    groups:\n"
        "      behavior: listen\n"
        "    broadcast:\n"
        "      port: 6499\n"
        "      auth: secret\n"
        "      behavior: autonomous\n",
        encoding="utf-8",
    )

    migrate_telegram_group_fields(tmp_path, tmp_path / "agents")

    tg = _tg(tmp_path / "global.yaml")
    # El valor que ya estaba en groups gana; el de broadcast se descarta.
    assert tg["groups"]["behavior"] == "listen"
    assert "behavior" not in tg["broadcast"]


def test_processes_agents_yaml(tmp_path: Path):
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "dev.yaml").write_text(
        "channels:\n"
        "  telegram:\n"
        "    broadcast:\n"
        "      remote:\n"
        "        host: 'h:1'\n"
        "        auth: s\n"
        "      behavior: autonomous\n",
        encoding="utf-8",
    )

    migrate_telegram_group_fields(tmp_path, tmp_path / "agents")

    tg = _tg(agents / "dev.yaml")
    assert tg["groups"] == {"behavior": "autonomous"}
    assert tg["broadcast"] == {"remote": {"host": "h:1", "auth": "s"}}


def test_idempotent_and_preserves_comments(tmp_path: Path):
    p = tmp_path / "global.yaml"
    p.write_text(_GLOBAL_WITH_MIX, encoding="utf-8")

    migrate_telegram_group_fields(tmp_path, tmp_path / "agents")
    first = p.read_text(encoding="utf-8")
    migrate_telegram_group_fields(tmp_path, tmp_path / "agents")
    second = p.read_text(encoding="utf-8")

    assert first == second  # segunda corrida no toca nada
    assert "# comentario del operador" in second  # ruamel preservó el comentario


def test_noop_without_broadcast(tmp_path: Path):
    p = tmp_path / "global.yaml"
    original = "channels:\n  telegram:\n    groups:\n      behavior: mention\n"
    p.write_text(original, encoding="utf-8")

    migrate_telegram_group_fields(tmp_path, tmp_path / "agents")

    assert p.read_text(encoding="utf-8") == original


def test_noop_if_files_do_not_exist(tmp_path: Path):
    migrate_telegram_group_fields(tmp_path, tmp_path / "agents")  # no debe explotar


def test_real_layout_agents_sibling_of_config(tmp_path):
    """Regresión del bug de path: en el layout REAL (``~/.inaki/agents/`` sibling
    de ``config/``) la migración derivaba agents como ``config_dir/"agents"`` y
    NUNCA tocaba los ficheros de agente. Con los campos viejos ignorados en
    silencio nadie lo notó; desde `config-falla-ruidoso` el agente sin migrar
    aborta el arranque."""
    config_dir = tmp_path / "config"
    agents_dir = tmp_path / "agents"
    config_dir.mkdir()
    (agents_dir / "sub-agents").mkdir(parents=True)
    (agents_dir / "dev.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "dev",
                "channels": {
                    "telegram": {"broadcast": {"behavior": "autonomous", "rate_limiter": 3}}
                },
            }
        ),
        encoding="utf-8",
    )

    migrate_telegram_group_fields(config_dir, agents_dir)

    doc = yaml.safe_load((agents_dir / "dev.yaml").read_text(encoding="utf-8"))
    telegram = doc["channels"]["telegram"]
    assert telegram["groups"] == {"behavior": "autonomous", "rate_limiter": 3}
    assert "broadcast" not in telegram, "el bloque vacío debe eliminarse (guard port-XOR-remote)"


def test_unknown_fields_do_not_abort_after_migration(tmp_path):
    """``allowed_user_ids`` / ``operator_user_ids`` ya no existen en el schema (una clave
    desconocida aborta el arranque): el camino REAL de arranque (``ensure_user_config``)
    los migra y la config carga."""
    from inaki.config import ensure_user_config, load_agent_config, load_global_config
    from tests.agents_on_disk import write_agent

    cfg_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    cfg_dir.mkdir()
    agents_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(
        "app: {name: Test}\n"
        "llm: {provider: groq, model: m}\n"
        "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
        "memories: {db_filename: ':memory:'}\n"
        "chat_history: {db_filename: /tmp/h.db}\n",
        encoding="utf-8",
    )
    (agents_dir / "dev.yaml").write_text(
        "id: dev\nname: Dev\ndescription: d\nchannels:\n  telegram:\n    token: T\n"
        "    allowed_user_ids: [11]\n    operator_user_ids: [11]\n",
        encoding="utf-8",
    )

    ensure_user_config(cfg_dir, agents_dir)

    # La migración trabaja sobre el layout VIEJO (un YAML por agente): el fichero ya
    # migrado se pasa a carpeta para cargarlo con el loader actual.
    new_value = tmp_path / "agents_nuevo"
    write_agent(new_value, "dev", (agents_dir / "dev.yaml").read_text(encoding="utf-8"))
    _, global_raw = load_global_config(cfg_dir)
    assert load_agent_config("dev", new_value, global_raw) is not None
