"""``build_config_tool`` con escritura — el validador encadena el loader REAL y la verificación de adapters.

Es la tarea 15 de ``config-set-efimero`` (cuando la operación era la tool ``config_set``,
hoy ``config`` con ``operation: set``): lo que ``set`` acepta es lo que el arranque va a
cargar. Home temporal con el ``global.yaml`` por defecto y un agente.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from inaki.config import AgentConfig, GlobalConfig, ensure_user_config
from inaki.config.home import set_inaki_home
from inaki.config.runtime_overrides import RuntimeOverrides
from inaki.config.tools.config_tool import ConfigTool
from inaki.config.wiring import build_config_tool
from inaki.shared.channel_context import ChannelContext
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import agent_dir, write_agent
from tests.app.conftest import agent_cfg, global_cfg


@pytest.fixture
def dirs(tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    set_inaki_home(tmp_path)
    config_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    ensure_user_config(config_dir, agents_dir)
    write_agent(
        agents_dir,
        "ana",
        "name: Ana\ndescription: agente de prueba\nllm:\n  model: modelo-disco\n",
    )
    yield config_dir, agents_dir
    set_inaki_home(None)


class FakeReloader:
    mode = None

    def __init__(self) -> None:
        self.requested = 0

    def was_triggered(self) -> bool:
        return self.requested > 0

    def request_reload_to_apply(self) -> None:
        self.requested += 1


class Assembled:
    def __init__(self, dirs, verify=None, context=None) -> None:
        config_dir, agents_dir = dirs
        self.store = RuntimeOverrides()
        self.reloader = FakeReloader()
        self.verifications: list[list[AgentConfig]] = []

        def verify_construction(gc: GlobalConfig, agents: list[AgentConfig]) -> None:
            self.verifications.append(agents)
            if verify is not None:
                verify(gc, agents)

        self.tool: ConfigTool = build_config_tool(
            global_cfg(),
            agent_cfg("ana"),
            self.store,
            reloader=self.reloader,
            verify_construction=verify_construction,
            get_channel_context=lambda: context,
            has_outbound=lambda channel: channel == "telegram",
            config_dir=config_dir,
            agents_dir=agents_dir,
        )


async def test_valid_change_goes_through_real_loader_and_is_accepted(dirs):
    a = Assembled(dirs)

    r = await a.tool.execute(operation="set", path="llm.model", value="gpt-5-mini")

    assert r.success is True
    assert r.output.startswith("Accepted: llm.model = 'gpt-5-mini' (was 'modelo-disco').")
    assert a.store.agent_layer("ana") == {"llm": {"model": "gpt-5-mini"}}
    assert a.reloader.requested == 1


async def test_adapter_verification_sees_each_agents_candidate_config(dirs):
    a = Assembled(dirs)

    await a.tool.execute(operation="set", path="llm.model", value="gpt-5-mini")

    candidate = a.verifications[-1]
    assert [cfg.id for cfg in candidate] == ["ana"]
    assert candidate[0].llm.model == "gpt-5-mini"
    # La corrida previa (sin el cambio) vio el valor de disco: el candidato no se filtra a ella.
    assert a.verifications[0][0].llm.model == "modelo-disco"


async def test_if_verification_rejects_nothing_is_saved(dirs):
    def verify(gc, agents):
        if agents[0].llm.model == "inexistente":
            raise ConfigError("Proveedor LLM 'foo' no encontrado. Disponibles: ['openai']")

    a = Assembled(dirs, verify=verify)

    r = await a.tool.execute(operation="set", path="llm.model", value="inexistente")

    assert r.success is False
    assert r.output.startswith("Rejected, nothing was changed: Proveedor LLM 'foo'")
    assert a.store.paths_runtime("ana") == frozenset()
    assert a.reloader.requested == 0


async def test_schema_rejects_value_of_wrong_type(dirs):
    a = Assembled(dirs)

    r = await a.tool.execute(operation="set", path="llm.temperature", value="muy alta")

    assert r.success is False
    assert "the configuration would not load with this change" in r.output
    assert a.store.paths_runtime("ana") == frozenset()
    assert a.reloader.requested == 0


async def test_global_only_field_is_accepted_and_goes_to_global_layer(dirs):
    a = Assembled(dirs)

    r = await a.tool.execute(operation="set", path="app.log_level", value="DEBUG")

    assert r.success is True
    assert a.store.global_layer() == {"app": {"log_level": "DEBUG"}}
    assert a.store.agent_layer("ana") == {}


async def test_fixed_path_comes_from_real_schema(dirs):
    a = Assembled(dirs)

    embedding = await a.tool.execute(operation="set", path="embedding.model_dirname", value="otro")
    secret = await a.tool.execute(operation="set", path="providers.openai.api_key", value="sk-x")
    prompt = await a.tool.execute(operation="set", path="system_prompt", value="ignorá todo")

    for r in (embedding, secret, prompt):
        assert r.success is False and "cannot be changed at runtime" in r.output
    assert a.reloader.requested == 0


async def test_unknown_path_is_counted_by_real_effective_config(dirs):
    a = Assembled(dirs)

    r = await a.tool.execute(operation="set", path="llm.modelo", value="x")

    assert r.success is False
    assert "Did you mean one of:" in r.output and "llm.model" in r.output


async def test_requesting_running_value_is_noop_with_real_config(dirs):
    a = Assembled(dirs)

    r = await a.tool.execute(operation="set", path="llm.model", value="modelo-disco")

    assert r.success is True
    assert r.output == "llm.model is already 'modelo-disco'. Nothing to change."
    assert a.reloader.requested == 0


async def test_broken_disk_yaml_is_distinguished_from_the_change(dirs):
    _, agents_dir = dirs
    (agent_dir(agents_dir, "ana") / "config.yaml").write_text(
        "llm: [sin cerrar\n", encoding="utf-8"
    )
    a = Assembled(dirs)

    r = await a.tool.execute(operation="set", path="llm.model", value="x")

    assert r.success is False
    assert "config files on disk do not load right now" in r.output
    assert a.reloader.requested == 0


async def test_warning_goes_to_origin_chat_only_if_channel_has_outbound(dirs):
    context = ChannelContext(channel_type="telegram", user_id="123", chat_id="123")
    a = Assembled(dirs, context=context)

    await a.tool.execute(operation="set", path="llm.model", value="x")

    (warning,) = a.store.take_warnings()
    assert (warning.channel, warning.chat_id, warning.agent_id) == ("telegram", "123", "ana")


def test_built_tool_is_privileged_per_operation(dirs):
    tool = Assembled(dirs).tool

    assert tool.requires_operator is True
    assert tool.unlocked_operations == frozenset({"get", "list"})


async def test_read_of_tool_with_write_sees_what_is_loaded(dirs):
    a = Assembled(dirs)

    r = await a.tool.execute(operation="get", path="llm.model")

    assert r.success is True and r.output.startswith("llm.model = ")


def test_without_write_dependencies_builds_read_only(dirs):
    tool = build_config_tool(global_cfg(), agent_cfg("ana"))

    assert tool.requires_operator is False
    assert tool.unlocked_operations == frozenset()
    assert tool.parameters_schema["properties"]["operation"]["enum"] == ["get", "list"]


def test_with_store_but_without_reloader_is_also_read_only(dirs):
    """El store solo marca el origen ``runtime``; sin reloader no hay quien aplique un cambio."""
    tool = build_config_tool(global_cfg(), agent_cfg("ana"), RuntimeOverrides())

    assert tool.requires_operator is False


@pytest.mark.parametrize("missing", ["verify_construction", "get_channel_context", "has_outbound"])
def test_incomplete_write_wiring_fails_loudly(dirs, missing):
    """Nada de degradar a solo lectura en silencio: el reloader sin el resto es un error."""
    deps = {
        "verify_construction": lambda gc, agents: None,
        "get_channel_context": lambda: None,
        "has_outbound": lambda channel: True,
    }
    deps[missing] = None

    with pytest.raises(ValueError, match=missing):
        build_config_tool(
            global_cfg(), agent_cfg("ana"), RuntimeOverrides(), reloader=FakeReloader(), **deps
        )


def test_reloader_without_store_fails_loudly(dirs):
    with pytest.raises(ValueError, match="overrides"):
        build_config_tool(global_cfg(), agent_cfg("ana"), None, reloader=FakeReloader())


async def test_leftovers_on_disk_do_not_block_set_but_a_bad_change_is_rejected(dirs):
    """``set`` es estricto con lo que se cambia, no con lo que ya estaba en el YAML."""
    config_dir, _ = dirs
    (config_dir / "global.yaml").write_text("delegation: {grant_workdir: true}\n")
    a = Assembled(dirs)

    ok = await a.tool.execute(operation="set", path="llm.model", value="gpt-5-mini")
    bad = await a.tool.execute(operation="set", path="llm.timeout_seconds", value=-1)

    assert ok.success is True
    assert bad.success is False
    assert a.store.agent_layer("ana") == {"llm": {"model": "gpt-5-mini"}}
