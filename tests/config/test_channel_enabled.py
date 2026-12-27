"""``channels.<canal>.enabled``: configurar un canal no es activarlo.

El valor efectivo sale del merge global → agente. Sin ``enabled`` el canal queda
apagado, y Telegram encendido sin token aborta la carga.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from inaki.channels.gateway.config import GatewayAgentConfig
from inaki.channels.telegram.config import TelegramChannelConfig, active_telegram_config
from inaki.config import AgentRegistry
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import write_agent

_GLOBAL: dict[str, Any] = {
    "llm": {"provider": "groq", "model": "m"},
    "embedding": {"provider": "e5_onnx", "model_dirname": "/tmp/m"},
    "memories": {"db_filename": ":memory:"},
    "chat_history": {"db_filename": "/tmp/h.db"},
}


def _registry(
    tmp_path: Path, channels: dict[str, Any], agents: dict[str, str], *, sub: bool = False
) -> AgentRegistry:
    agents_dir = tmp_path / "agents"
    for agent_id, block in agents.items():
        write_agent(agents_dir, agent_id, f"name: {agent_id}\ndescription: d\n{block}", sub=sub)
    return AgentRegistry(agents_dir, {**_GLOBAL, "channels": channels})


def _with(registry: AgentRegistry, channel: str) -> set[str]:
    return {a.id for a in registry.agents_with_channel(channel)}


@pytest.mark.parametrize("model", [TelegramChannelConfig, GatewayAgentConfig])
def test_channels_are_off_by_default(model: type) -> None:
    assert model().enabled is False


def test_declared_block_without_enabled_stays_off(tmp_path: Path) -> None:
    registry = _registry(tmp_path, {}, {"a": "channels:\n  gateway: {}\n  telegram: {token: T}\n"})
    assert _with(registry, "gateway") == set()
    assert _with(registry, "telegram") == set()
    assert active_telegram_config(registry.get("a")) is None


def test_global_defaults_do_not_activate_and_the_agent_turns_it_on(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        {
            "gateway": {"enabled": False, "add_llm_timestamp": True},
            "telegram": {"enabled": False, "reactions": True},
        },
        {
            "a": "channels:\n  gateway: {enabled: true}\n  telegram: {enabled: true, token: T}\n",
            "b": "",
            "c": "",
        },
    )
    assert _with(registry, "gateway") == {"a"}
    assert _with(registry, "telegram") == {"a"}
    telegram = active_telegram_config(registry.get("a"))
    assert telegram is not None and telegram.reactions is True
    gateway = registry.get("a").active_channel("gateway", GatewayAgentConfig)
    assert gateway is not None and gateway.add_llm_timestamp is True


def test_global_enabled_reaches_everyone_except_who_turns_it_off(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        {"gateway": {"enabled": True}},
        {"a": "", "b": "", "c": "channels:\n  gateway: {enabled: false}\n"},
    )
    assert _with(registry, "gateway") == {"a", "b"}


def test_enabled_telegram_without_token_is_an_error_naming_the_agents(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"channels\.telegram\.token.*\[b\]"):
        _registry(
            tmp_path,
            {"telegram": {"enabled": True}},
            {"a": "channels:\n  telegram: {token: T}\n", "b": ""},
        )


def test_sub_agent_inheriting_enabled_telegram_does_not_need_a_token(tmp_path: Path) -> None:
    registry = _registry(tmp_path, {"telegram": {"enabled": True}}, {"worker": ""}, sub=True)
    assert _with(registry, "telegram") == set()


def test_disabled_telegram_does_not_count_as_a_duplicated_token(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        {"telegram": {"token": "SAME"}},
        {"a": "channels:\n  telegram: {enabled: true}\n", "b": ""},
    )
    assert _with(registry, "telegram") == {"a"}


def test_channel_without_a_switch_is_never_active(tmp_path: Path) -> None:
    """``cli`` no arranca nada: su bloque se lee igual, pero no es un canal activable."""
    registry = _registry(tmp_path, {}, {"a": "channels:\n  cli: {user: ana}\n"})
    assert registry.get("a").is_channel_active("cli") is False
    assert "cli" in registry.get("a").channels
