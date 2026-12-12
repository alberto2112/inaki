"""Capa de overrides de runtime en el loader (tarea 5 de ``config-set-efimero``).

Orden efectivo: ``global.yaml → runtime-global → [extra_base] → agents/{main,sub}/<id>/ →
runtime-agente``. El override se valida con el MISMO schema que el YAML y se
mergea con el motor único; sin override el comportamiento es idéntico al de antes.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from inaki.config import AgentRegistry, ensure_user_config, load_agent_config, load_global_config
from inaki.config.home import set_inaki_home
from inaki.config.runtime_overrides import OverrideEntry, RuntimeOverrides
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import write_agent


@pytest.fixture
def dirs(tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    """``(config_dir, agents_dir)`` de una instancia aislada, con el ``global.yaml`` por defecto."""
    set_inaki_home(tmp_path)
    config_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    ensure_user_config(config_dir, agents_dir)
    yield config_dir, agents_dir
    set_inaki_home(None)


def _agent(agents_dir: Path, agent_id: str, extra: str = "", *, sub: bool = False) -> None:
    write_agent(
        agents_dir,
        agent_id,
        f"name: {agent_id}\ndescription: agente de prueba\n{extra}",
        sub=sub,
    )


def _global_yaml(config_dir: Path, block: str, value: dict) -> None:
    """Pisa un bloque top-level del ``global.yaml`` generado por defecto."""
    path = config_dir / "global.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data[block] = value
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


class TestLoadGlobalConfigWithRuntime:
    def test_override_overrides_yaml_value(self, dirs):
        config_dir, _ = dirs
        base, _ = load_global_config(config_dir)
        assert base.app.log_level == "INFO"  # el default del global.yaml generado

        gc, _ = load_global_config(config_dir, runtime={"app": {"log_level": "DEBUG"}})

        assert gc.app.log_level == "DEBUG"

    def test_override_merges_with_yaml_block(self, dirs):
        config_dir, _ = dirs
        base, _ = load_global_config(config_dir)

        gc, _ = load_global_config(config_dir, runtime={"app": {"log_level": "DEBUG"}})

        # Solo cambia la clave del override: el resto del bloque se hereda del YAML.
        assert gc.app.name == base.app.name
        assert gc.app.log_format == base.app.log_format

    def test_returned_global_raw_includes_override(self, dirs):
        # Es la base de los agentes: el override global tiene que llegarles.
        config_dir, _ = dirs

        _, global_raw = load_global_config(config_dir, runtime={"llm": {"temperature": 0.25}})

        assert global_raw["llm"]["temperature"] == 0.25

    def test_without_runtime_or_with_empty_runtime_is_identical(self, dirs):
        config_dir, _ = dirs
        without_arg = load_global_config(config_dir)

        with_none = load_global_config(config_dir, runtime=None)
        with_empty = load_global_config(config_dir, runtime={})

        assert with_none[0].model_dump() == without_arg[0].model_dump()
        assert with_empty[0].model_dump() == without_arg[0].model_dump()
        assert with_empty[1] == without_arg[1]

    def test_unknown_key_in_override_is_rejected_naming_layer(self, dirs):
        config_dir, _ = dirs

        with pytest.raises(ConfigError, match="override de runtime.*'llmm'.*llm"):
            load_global_config(config_dir, runtime={"llmm": {"model": "x"}})

    def test_agent_block_does_not_enter_via_global_layer(self, dirs):
        # `id` es de AgentConfig: la capa runtime-global es solo GlobalConfig.
        config_dir, _ = dirs

        with pytest.raises(ConfigError, match="override de runtime.*'id'"):
            load_global_config(config_dir, runtime={"id": "otro"})

    def test_unknown_field_inside_block_is_rejected_by_schema(self, dirs):
        # El mismo `extra="forbid"` que valida el YAML valida el override.
        config_dir, _ = dirs

        with pytest.raises(ValidationError, match="log_levl.*Quisiste decir 'log_level'"):
            load_global_config(config_dir, runtime={"app": {"log_levl": "DEBUG"}})

    def test_scalar_over_block_is_shape_conflict_naming_layer(self, dirs):
        config_dir, _ = dirs

        with pytest.raises(ConfigError, match=r"Conflicto de tipos.*runtime"):
            load_global_config(config_dir, runtime={"app": "x"})

    def test_load_with_knowledge_override_does_not_empty_store(self, dirs):
        # Regresión: `load_global_config` hace `knowledge_raw.pop("sources")` sobre el dict
        # mergeado, y `deep_merge` pone el override POR REFERENCIA. El store entrega copias.
        config_dir, _ = dirs
        source = {"id": "docs", "type": "document", "path": "/tmp/docs"}
        store = RuntimeOverrides()
        store.add(OverrideEntry.for_target("a", "knowledge", {"sources": [source]}), None)

        gc, _ = load_global_config(config_dir, runtime=store.global_layer())

        assert [s.id for s in gc.knowledge.sources] == ["docs"]  # el loader SÍ la vio
        assert store.global_layer() == {
            "knowledge": {"sources": [source]}
        }  # y el store la conserva


class TestLoadAgentConfigWithRuntime:
    def test_override_overrides_agent_yaml(self, dirs):
        config_dir, agents_dir = dirs
        _agent(agents_dir, "dev", "llm:\n  model: del-agente\n")
        _, global_raw = load_global_config(config_dir)

        without = load_agent_config("dev", agents_dir, global_raw)
        with_ = load_agent_config(
            "dev", agents_dir, global_raw, runtime={"llm": {"model": "de-runtime"}}
        )

        assert without is not None and without.llm.model == "del-agente"
        assert with_ is not None and with_.llm.model == "de-runtime"

    def test_override_keeps_what_it_does_not_override(self, dirs):
        config_dir, agents_dir = dirs
        _agent(agents_dir, "dev", "llm:\n  model: del-agente\n  temperature: 0.7\n")
        _, global_raw = load_global_config(config_dir)

        cfg = load_agent_config(
            "dev", agents_dir, global_raw, runtime={"llm": {"model": "de-runtime"}}
        )

        assert cfg is not None
        assert (cfg.llm.model, cfg.llm.temperature) == ("de-runtime", 0.7)

    def test_runtime_override_beats_agent_yaml_and_that_beats_global(self, dirs):
        config_dir, agents_dir = dirs
        _global_yaml(config_dir, "tools", {"semantic_routing_top_k": 2})
        _agent(agents_dir, "dev", "tools:\n  semantic_routing_top_k: 4\n")
        _, global_raw = load_global_config(config_dir)

        without = load_agent_config("dev", agents_dir, global_raw)
        with_ = load_agent_config(
            "dev", agents_dir, global_raw, runtime={"tools": {"semantic_routing_top_k": 9}}
        )

        assert without is not None and without.tools.semantic_routing_top_k == 4
        assert with_ is not None and with_.tools.semantic_routing_top_k == 9

    def test_unknown_key_is_rejected_naming_layer(self, dirs):
        config_dir, agents_dir = dirs
        _agent(agents_dir, "dev")
        _, global_raw = load_global_config(config_dir)

        with pytest.raises(ConfigError, match="override de runtime.*'llmm'"):
            load_agent_config("dev", agents_dir, global_raw, runtime={"llmm": {"model": "x"}})

    def test_harness_global_block_does_not_enter_via_agent_layer(self, dirs):
        # `user` es GlobalConfig-only: por la capa del agente es un error, no un override mudo.
        config_dir, agents_dir = dirs
        _agent(agents_dir, "dev")
        _, global_raw = load_global_config(config_dir)

        with pytest.raises(ConfigError, match="override de runtime.*GLOBAL"):
            load_agent_config("dev", agents_dir, global_raw, runtime={"user": {"timezone": "UTC"}})

    def test_does_not_mutate_received_global_raw(self, dirs):
        config_dir, agents_dir = dirs
        _agent(agents_dir, "dev")
        _, global_raw = load_global_config(config_dir)
        before = copy.deepcopy(global_raw)

        load_agent_config("dev", agents_dir, global_raw, runtime={"llm": {"model": "x"}})

        assert global_raw == before

    def test_without_runtime_agent_is_identical(self, dirs):
        config_dir, agents_dir = dirs
        _agent(agents_dir, "dev", "llm:\n  model: m\n")
        _, global_raw = load_global_config(config_dir)

        without = load_agent_config("dev", agents_dir, global_raw)
        with_none = load_agent_config("dev", agents_dir, global_raw, runtime=None)

        assert without is not None and with_none is not None
        assert with_none.model_dump() == without.model_dump()


class TestAgentRegistryWithRuntime:
    def test_applies_layer_only_to_owner_agent(self, dirs):
        config_dir, agents_dir = dirs
        _agent(agents_dir, "alpha")
        _agent(agents_dir, "beta")
        _, global_raw = load_global_config(config_dir)

        registry = AgentRegistry(
            agents_dir, global_raw, runtime_per_agent={"alpha": {"llm": {"model": "rt"}}}
        )

        assert registry.get("alpha").llm.model == "rt"
        assert registry.get("beta").llm.model != "rt"

    def test_sub_agent_does_not_receive_overrides_even_if_id_matches(self, dirs):
        config_dir, agents_dir = dirs
        _agent(agents_dir, "alpha")
        _agent(agents_dir, "helper", sub=True)
        _, global_raw = load_global_config(config_dir)

        registry = AgentRegistry(
            agents_dir, global_raw, runtime_per_agent={"helper": {"llm": {"model": "rt"}}}
        )

        assert registry.is_sub_agent("helper")
        assert registry.get("helper").llm.model != "rt"

    def test_agent_id_without_file_in_map_is_ignored(self, dirs):
        config_dir, agents_dir = dirs
        _agent(agents_dir, "alpha")
        _, global_raw = load_global_config(config_dir)

        registry = AgentRegistry(
            agents_dir, global_raw, runtime_per_agent={"fantasma": {"llm": {"model": "rt"}}}
        )

        assert [a.id for a in registry.list_all()] == ["alpha"]

    def test_invalid_agent_override_aborts_load(self, dirs):
        config_dir, agents_dir = dirs
        _agent(agents_dir, "alpha")
        _, global_raw = load_global_config(config_dir)

        with pytest.raises(ConfigError, match="override de runtime"):
            AgentRegistry(agents_dir, global_raw, runtime_per_agent={"alpha": {"nope": 1}})

    def test_without_per_agent_runtime_is_identical(self, dirs):
        config_dir, agents_dir = dirs
        _agent(agents_dir, "alpha")
        _, global_raw = load_global_config(config_dir)

        without = AgentRegistry(agents_dir, global_raw)
        with_ = AgentRegistry(agents_dir, global_raw, runtime_per_agent=None)

        assert with_.get("alpha").model_dump() == without.get("alpha").model_dump()


class TestBootstrapWithOverrides:
    def test_store_reaches_global_and_agents(self, dirs):
        from inaki.app.bootstrap import bootstrap

        config_dir, agents_dir = dirs
        _agent(agents_dir, "alpha")
        store = RuntimeOverrides()
        store.add(OverrideEntry.for_target("alpha", "llm.model", "rt-modelo"), None)
        store.add(OverrideEntry.for_target("alpha", "user.timezone", "Asia/Tokyo"), None)

        gc, registry = bootstrap(config_dir, agents_dir, overrides=store)

        assert registry.get("alpha").llm.model == "rt-modelo"
        assert gc.user.timezone == "Asia/Tokyo"

    def test_per_agent_override_does_not_leak_to_other_agents(self, dirs):
        from inaki.app.bootstrap import bootstrap

        config_dir, agents_dir = dirs
        _agent(agents_dir, "alpha")
        _agent(agents_dir, "beta")
        store = RuntimeOverrides()
        # `llm.temperature` es de AgentConfig: va a la capa de alpha y beta no se entera.
        store.add(OverrideEntry.for_target("alpha", "llm.temperature", 0.11), None)

        _, registry = bootstrap(config_dir, agents_dir, overrides=store)

        assert registry.get("alpha").llm.temperature == 0.11
        assert registry.get("beta").llm.temperature != 0.11  # per-agente: beta no se entera

    def test_without_overrides_bootstrap_is_unchanged(self, dirs):
        from inaki.app.bootstrap import bootstrap

        config_dir, agents_dir = dirs
        _agent(agents_dir, "alpha", "llm:\n  model: del-yaml\n")

        _, registry = bootstrap(config_dir, agents_dir)
        _, registry_with_empty_store = bootstrap(
            config_dir, agents_dir, overrides=RuntimeOverrides()
        )

        assert registry.get("alpha").llm.model == "del-yaml"
        assert registry_with_empty_store.get("alpha").llm.model == "del-yaml"
