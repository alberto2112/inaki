"""Guard de la validación de ``channels`` contra el registro de canales.

Antes ``AgentConfig.channels`` era un ``dict[str, dict[str, Any]]`` opaco: sus
26 campos —el 14% del schema— no se validaban NUNCA al cargar. Un typo de tipo,
una topología de broadcast inválida o un canal inexistente viajaban hasta el
primer uso en runtime, o se comían un default silencioso.

La validación vive en el schema (``field_validator`` de ``AgentConfig``) y no en
el loader a propósito: es la ÚNICA puerta, y cubre por igual los cuatro caminos
que construyen un ``AgentConfig`` (loader, builder efímero del delegate, admin
server y tests).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from inaki.channels.cli.config import CliChannelConfig
from inaki.channels.telegram.config import TelegramChannelConfig, telegram_config
from inaki.config import (
    AgentConfig,
    load_agent_config,
    load_global_config,
)
from inaki.config.channels import registered_channels
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import write_agent

_BASE: dict[str, Any] = {
    "id": "dev",
    "name": "Dev",
    "description": "agente de prueba",
    "llm": {},
    "embedding": {},
    "memories": {},
    "chat_history": {},
}


def _agent(channels: dict) -> AgentConfig:
    return AgentConfig(**_BASE, channels=channels)


# ---------------------------------------------------------------------------
# Coerción a modelo tipado
# ---------------------------------------------------------------------------


def test_block_arrives_typed_with_schema_defaults() -> None:
    cfg = _agent({"telegram": {"token": "TKN"}})

    tg = telegram_config(cfg)
    assert isinstance(tg, TelegramChannelConfig)
    assert tg.token == "TKN"
    # Los defaults los pone el schema — no cada consumidor por su cuenta.
    assert tg.reactions is False


def test_property_returns_none_if_channel_not_declared() -> None:
    cfg = _agent({"cli": {"user": "alberto"}})

    assert telegram_config(cfg) is None
    cli = cfg.channel("cli", CliChannelConfig)
    assert isinstance(cli, CliChannelConfig)
    assert cli.user == "alberto"


def test_empty_or_null_block_equals_all_defaults() -> None:
    assert telegram_config(_agent({"telegram": {}})).token == ""  # type: ignore[union-attr]
    assert telegram_config(_agent({"telegram": None})).token == ""  # type: ignore[union-attr]


def test_already_built_model_passes_without_revalidation() -> None:
    """El builder efímero y el admin pueden pasar el modelo directo."""
    model = TelegramChannelConfig(token="T")

    assert telegram_config(_agent({"telegram": model})) is model


def test_without_channels_there_are_no_channels() -> None:
    cfg = AgentConfig(**_BASE)

    assert cfg.channels == {}
    assert telegram_config(cfg) is None and cfg.channel("cli", CliChannelConfig) is None


# ---------------------------------------------------------------------------
# Lo que ahora FALLA y antes pasaba en silencio
# ---------------------------------------------------------------------------


def test_unknown_channel_is_error_and_lists_supported() -> None:
    with pytest.raises(ValidationError) as exc:
        _agent({"slack": {"token": "x"}})

    message = str(exc.value)
    assert "channels.slack" in message
    assert "telegram" in message and "cli" in message


def test_broadcast_block_at_wrong_level_aborts() -> None:
    """``channels.broadcast`` no es un canal: el único path válido es
    ``channels.telegram.broadcast``. Antes se descartaba y el puerto quedaba
    cerrado sin una pista (nota `broadcast-arranque-observable`)."""
    with pytest.raises(ValidationError, match="channels.broadcast"):
        _agent({"broadcast": {"server": {"port": 6499}}})


def test_invalid_type_in_channel_field() -> None:
    with pytest.raises(ValidationError, match="channels.telegram"):
        _agent({"telegram": {"reactions": "puede ser"}})


def test_block_that_is_not_a_mapping() -> None:
    with pytest.raises(ValidationError, match="channels.telegram"):
        _agent({"telegram": "token-suelto"})


@pytest.mark.parametrize(
    "broadcast, reason",
    [
        ({"enabled": True, "port": 6499, "auth": "s"}, "formato viejo: port suelto"),
        ({"enabled": True, "remote": "otro:6499", "auth": "s"}, "formato viejo: remote"),
        ({"enabled": True, "server": {"port": 6499}}, "sin auth"),
        ({"enabled": True, "server": {"port": 80}, "auth": "s"}, "puerto privilegiado"),
        (
            {
                "enabled": True,
                "server": {"port": 6499},
                "client": {"host": "h", "port": 6499},
                "auth": "s",
            },
            "server XOR client",
        ),
    ],
)
def test_invalid_broadcast_topology_aborts(broadcast: dict, reason: str) -> None:
    """El wiring ya no puede tragarse esto en silencio: falla al construir.

    Antes ``_wire_broadcast_for_agent`` revalidaba el bloque en un try/except y,
    al fallar, se llevaba puestos el transporte de broadcast Y el rate limiter de
    grupos con el daemon arrancando sano.
    """
    with pytest.raises(ValidationError, match="channels.telegram"):
        _agent({"telegram": {"token": "T", "broadcast": broadcast}})


# ---------------------------------------------------------------------------
# El registry es la fuente única
# ---------------------------------------------------------------------------


def test_registry_covers_channels_the_schema_exposes() -> None:
    """Si alguien agrega un canal, tiene que estar en el registry: es lo que
    validan el loader, el setup TUI y el generador de la referencia."""
    registry = registered_channels()
    assert set(registry) == {"telegram", "cli", "gateway"}
    assert registry["telegram"].model is TelegramChannelConfig
    assert registry["cli"].model is CliChannelConfig


# ---------------------------------------------------------------------------
# Integración con el loader
# ---------------------------------------------------------------------------


def _write_home(tmp_path: Path, agent_yaml: str) -> tuple[Path, Path]:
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
    write_agent(agents_dir, "dev", agent_yaml)
    return cfg_dir, agents_dir


def test_loader_delivers_typed_channel(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _write_home(
        tmp_path,
        "name: Dev\ndescription: d\n"
        "channels:\n  telegram:\n    token: TKN\n    allowed_chat_ids: [-100]\n",
    )
    _, global_raw = load_global_config(cfg_dir)

    agent = load_agent_config("dev", agents_dir, global_raw)

    assert agent is not None
    tg = telegram_config(agent)
    assert isinstance(tg, TelegramChannelConfig)
    assert tg.allowed_chat_ids == [-100]


def test_loader_aborts_with_invalid_channel(tmp_path: Path) -> None:
    """El canal roto ABORTA el arranque nombrando su path y el fichero.

    La Fase 2 hizo que el error se detectara (antes ni siquiera se validaba);
    la Fase 4 lo convirtió en fatal. Hasta entonces el agente desaparecía del
    registry con un WARNING, que en la práctica significa un bot que no
    responde sin nada que lo relacione con el daemon "sano".
    """
    cfg_dir, agents_dir = _write_home(
        tmp_path,
        "name: Dev\ndescription: d\nchannels:\n  slack:\n    token: TKN\n",
    )
    _, global_raw = load_global_config(cfg_dir)

    with pytest.raises(ConfigError) as exc:
        load_agent_config("dev", agents_dir, global_raw)

    message = str(exc.value)
    assert "channels.slack" in message
    assert "canal desconocido" in message
    assert "main/dev" in message, "el error debe nombrar el fichero a corregir"


def test_global_flags_do_not_contaminate_adapters_dict(tmp_path: Path) -> None:
    """``channels.thinking_indicator`` (global) comparte clave con el dict de
    adapters del agente. Sin el filtro, el merge lo colaría y abortaría el
    arranque como canal desconocido."""
    cfg_dir, agents_dir = _write_home(
        tmp_path, "name: Dev\ndescription: d\nchannels:\n  telegram:\n    token: T\n"
    )
    with (cfg_dir / "global.yaml").open("a", encoding="utf-8") as f:
        f.write("channels:\n  thinking_indicator: true\n")
    _, global_raw = load_global_config(cfg_dir)

    agent = load_agent_config("dev", agents_dir, global_raw)

    assert agent is not None
    assert set(agent.channels) == {"telegram"}
