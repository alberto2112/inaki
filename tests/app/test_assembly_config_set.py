"""``ensamblar(overrides=)``: dónde vive ``config`` con ``set`` y con qué reloader.

Con el store del proceso, cada agente REGULAR recibe la tool ``config`` con la operación
``set`` (privilegiada) y el ``DaemonReloader`` descarta ese mismo store en un reload manual.
Sin store (``inaki chat``, tests) o en un sub-agente no hay reload que aplique el cambio, así
que la tool ``config`` se construye de solo lectura.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

from inaki.app.assembly import assemble
from inaki.config.runtime_overrides import OverrideEntry, RuntimeOverrides
from tests.app.conftest import FakeRegistry, agent_cfg, global_cfg


def _assemble(home: Path, store: RuntimeOverrides | None, *agents, subs=None):
    registry = FakeRegistry(list(agents), subs)  # type: ignore[arg-type]
    return assemble(
        global_cfg(),
        registry,  # type: ignore[arg-type]
        config_dir=home / "config",
        overrides=store,
    )


def test_with_overrides_each_regular_agent_has_privileged_set(
    home: Path, fake_edges: AsyncMock
) -> None:
    harness = _assemble(home, RuntimeOverrides(), agent_cfg("a"), agent_cfg("b"))

    for agent in ("a", "b"):
        tools = harness.agents[agent].tools
        assert "config_set" not in tools._tools  # fusionada en `config`
        assert tools.requires_operator("config", {"operation": "set"}) is True
        assert tools.requires_operator("config", {"operation": "get"}) is False
        assert tools.requires_operator("config", {"operation": "list"}) is False


def test_without_overrides_config_is_read_only(home: Path, fake_edges: AsyncMock) -> None:
    harness = _assemble(home, None, agent_cfg("a"))

    tools = harness.agents["a"].tools
    assert "config_set" not in tools._tools
    assert "config" in tools._tools
    assert tools.requires_operator("config", {"operation": "set"}) is False
    assert tools._tools["config"].parameters_schema["properties"]["operation"]["enum"] == [
        "get",
        "list",
    ]


def test_sub_agent_has_read_only_config(home: Path, fake_edges: AsyncMock) -> None:
    # El store solo se aplica a agentes regulares (`runtime_per_agent`): una tool
    # que aceptara cambios para un sub-agente los guardaría sin que nada los aplique.
    harness = _assemble(home, RuntimeOverrides(), agent_cfg("a"), subs=[agent_cfg("worker")])

    regular = harness.agents["a"].tools._tools["config"]
    sub = harness.agents["worker"].tools._tools["config"]
    assert regular.parameters_schema["properties"]["operation"]["enum"] == ["get", "list", "set"]
    assert sub.parameters_schema["properties"]["operation"]["enum"] == ["get", "list"]
    assert harness.agents["worker"].tools.requires_operator("config", {"operation": "set"}) is False


def test_harness_reloader_discards_process_store(home: Path, fake_edges: AsyncMock) -> None:
    store = RuntimeOverrides()
    store.add(OverrideEntry.for_target("a", "llm.model", "x"), None)
    harness = _assemble(home, store, agent_cfg("a"))

    discarded = harness.reloader.request_reload()

    assert discarded == ["a: llm.model = 'x'"]
    assert store.paths_runtime("a") == frozenset()


def test_config_get_sees_store_overrides_as_runtime(home: Path, fake_edges: AsyncMock) -> None:
    store = RuntimeOverrides()
    store.add(OverrideEntry.for_target("a", "llm.temperature", 0.1), None)
    harness = _assemble(home, store, agent_cfg("a"))

    import asyncio

    r = asyncio.run(
        harness.agents["a"].tools.execute(
            "config", {"operation": "get", "path": "llm.temperature"}, operator=False
        )
    )

    assert "[runtime]" in r.output
