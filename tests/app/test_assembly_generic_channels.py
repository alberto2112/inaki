"""Los puntos de enganche del ensamblador para un canal que NO es Telegram.

Se prueban con un canal FALSO registrado en el propio test: voz y timestamp por
capacidad declarada (``WithTimestamp``), el cableado por agente
(``_PER_AGENT_CHANNELS``) y los canales globales, construidos UNA vez
(``_GLOBAL_CHANNELS``).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from inaki.app import assembly
from inaki.app.assembly import _GlobalChannel, _PerAgentChannel, assemble
from inaki.app.runtime import AgentRuntime
from inaki.app.settings import build_run_agent_settings
from inaki.config import GlobalConfig, TranscriptionConfig
from inaki.config import channels as channel_registry
from inaki.config.channels import register_channel
from inaki.kernel.ports.channel_port import IChannel
from inaki.shared.channel_capabilities import WithTimestamp
from inaki.shared.errors import ConfigError
from tests.app.conftest import FakeRegistry, agent_cfg, global_cfg


class _FakeModel(BaseModel):
    enabled: bool = False
    add_llm_timestamp: bool = False


class _ModelWithoutCapabilities(BaseModel):
    enabled: bool = False
    flag: bool = False


class _FakeListener(BaseModel):
    port: int = 1234


@pytest.fixture(autouse=True)
def _fake_channels() -> Iterator[None]:
    previous = dict(channel_registry.registered_channels())
    register_channel("falso", _FakeModel, global_model=_FakeListener)
    register_channel("mudo", _ModelWithoutCapabilities)
    yield
    channel_registry._registry.clear()
    channel_registry._registry.update(previous)


def _cfg(channels: dict[str, Any], transcription: TranscriptionConfig | None = None):
    return agent_cfg("a", channels=channels, transcription=transcription)


# --- Protocols ----------------------------------------------------------------


def test_models_satisfy_capabilities_structurally() -> None:
    from inaki.channels.telegram.config import TelegramChannelConfig

    assert isinstance(TelegramChannelConfig(), WithTimestamp)
    assert not isinstance(_ModelWithoutCapabilities(), WithTimestamp)


# --- Timestamps por capacidad declarada ---------------------------------------


def test_timestamp_channels_comes_from_the_models() -> None:
    cfg = _cfg({"falso": {"add_llm_timestamp": True}, "telegram": {"add_llm_timestamp": True}})
    assert build_run_agent_settings(cfg).timestamp_channels == frozenset({"falso", "telegram"})


def test_timestamp_channels_only_those_that_ask_for_it() -> None:
    cfg = _cfg({"falso": {}, "mudo": {}, "telegram": {"add_llm_timestamp": True}})
    assert build_run_agent_settings(cfg).timestamp_channels == frozenset({"telegram"})
    assert build_run_agent_settings(_cfg({})).timestamp_channels == frozenset()


# --- Cableado por agente ------------------------------------------------------


def _assemble(home: Path, *agents: Any, subs: list | None = None, gcfg: GlobalConfig | None = None):
    registry = FakeRegistry(list(agents), subs)
    return assemble(gcfg or global_cfg(), registry, config_dir=home / "config")  # type: ignore[arg-type]


def test_per_agent_wiring_runs_only_for_whoever_declares_the_channel(
    home: Path, fake_edges: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def _wire(b, global_cfg, harness, registries) -> None:
        seen.append(b.cfg.id)
        registries.links["falso"] = "enlace"

    monkeypatch.setattr(
        assembly,
        "_PER_AGENT_CHANNELS",
        (*assembly._PER_AGENT_CHANNELS, _PerAgentChannel("falso", _wire)),
    )
    _assemble(home, agent_cfg("con", channels={"falso": {"enabled": True}}), agent_cfg("sin"))
    assert seen == ["con"]


# --- Canales globales ---------------------------------------------------------


class _FakeChannel(IChannel):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...


def _gcfg_with_listener() -> GlobalConfig:
    return global_cfg().model_copy(update={"listeners": {"falso": _FakeListener(port=777)}})


def test_global_channel_built_once_with_filtered_agents_and_gate(
    home: Path, fake_edges: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Any, Mapping[str, AgentRuntime], Any]] = []
    channel = _FakeChannel()

    def _build(listener, agents, identity_gate, reloader, avatars):
        calls.append((listener, agents, identity_gate))
        return channel

    monkeypatch.setattr(assembly, "_GLOBAL_CHANNELS", (_GlobalChannel("falso", _build),))
    h = _assemble(
        home,
        agent_cfg("a1", channels={"falso": {"enabled": True}}),
        agent_cfg("a2"),
        agent_cfg("a3", channels={"falso": {"enabled": True}}),
        gcfg=_gcfg_with_listener(),
    )
    assert len(calls) == 1
    listener, agents, gate = calls[0]
    assert listener.port == 777
    assert set(agents) == {"a1", "a3"}
    assert agents["a1"] is h.agents["a1"]
    assert gate == h.identity.identify
    assert [c for c in h.channels if c is channel] == [channel]


def test_global_channel_without_agents_declaring_it_is_not_built(
    home: Path, fake_edges: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _build(*a):
        raise AssertionError("no debía construirse")

    monkeypatch.setattr(assembly, "_GLOBAL_CHANNELS", (_GlobalChannel("falso", _build),))
    h = _assemble(home, agent_cfg("a1"), gcfg=_gcfg_with_listener())
    assert h.channels == ()


def test_without_agents_declaring_a_global_channel_nothing_is_built(
    home: Path, fake_edges: AsyncMock
) -> None:
    assert [c.name for c in assembly._GLOBAL_CHANNELS] == ["gateway"]
    assert _assemble(home, agent_cfg("a1")).channels == ()


def test_global_channel_without_listener_block_uses_model_defaults(
    home: Path, fake_edges: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def _build(listener, agents, gate, reloader, avatars):
        seen.append(listener)
        return _FakeChannel()

    monkeypatch.setattr(assembly, "_GLOBAL_CHANNELS", (_GlobalChannel("falso", _build),))
    _assemble(home, agent_cfg("a1", channels={"falso": {"enabled": True}}))
    assert seen[0].port == 1234


def test_global_channel_whose_channel_declares_no_global_model_is_loud_error(
    home: Path, fake_edges: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        assembly, "_GLOBAL_CHANNELS", (_GlobalChannel("mudo", lambda *a: _FakeChannel()),)
    )
    with pytest.raises(ConfigError, match="mudo"):
        _assemble(home, agent_cfg("a1", channels={"mudo": {"enabled": True}}))


def test_global_channel_that_cannot_be_built_does_not_bring_down_harness(
    home: Path, fake_edges: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _build(*a):
        raise ValueError("puerto ocupado")

    monkeypatch.setattr(assembly, "_GLOBAL_CHANNELS", (_GlobalChannel("falso", _build),))
    h = _assemble(home, agent_cfg("a1", channels={"falso": {"enabled": True}}))
    assert h.channels == ()


def test_disabled_channel_is_not_wired_and_leaves_a_trace(
    home: Path,
    fake_edges: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Un bloque sin ``enabled`` no enciende nada, y el arranque lo dice por agente."""

    def _wire(*a):
        raise AssertionError("no debía cablearse")

    monkeypatch.setattr(assembly, "_PER_AGENT_CHANNELS", (_PerAgentChannel("falso", _wire),))
    monkeypatch.setattr(assembly, "_GLOBAL_CHANNELS", (_GlobalChannel("falso", _wire),))
    with caplog.at_level("INFO"):
        h = _assemble(
            home,
            agent_cfg("a1", channels={"falso": {}, "telegram": {"token": "T"}}),
            gcfg=_gcfg_with_listener(),
        )
    assert h.channels == ()
    skipped = {
        getattr(r, "resource", None)
        for r in caplog.records
        if getattr(r, "event", "") == "startup.resource"
        and getattr(r, "status", None) == "skip"
        and getattr(r, "agent", None) == "a1"
    }
    assert {"falso", "telegram"} <= skipped
