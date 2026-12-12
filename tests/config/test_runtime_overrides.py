"""Store de overrides de runtime (tarea 4 de ``config-set-efimero``).

Dominio puro del módulo config: una lista ORDENADA de entradas que se materializan
en capas con el motor único de merge (``inaki/config/merge.py``), más los avisos
pendientes para el chat que pidió el cambio.
"""

from __future__ import annotations

import pytest

from inaki.config.runtime_overrides import (
    PendingWarning,
    OverrideEntry,
    RuntimeOverrides,
    target_of,
)
from inaki.shared.errors import ConfigError


def _agent(agent_id: str, path: str, value) -> OverrideEntry:
    return OverrideEntry.for_target(agent_id, path, value)


class TestTargetDerivedFromSchema:
    @pytest.mark.parametrize(
        "path",
        ["llm.model", "tools.pinned", "memories.consolidation.enabled", "transcription"],
    )
    def test_block_the_agent_declares_goes_to_agent(self, path):
        assert target_of(path) == "agente"

    @pytest.mark.parametrize(
        "path",
        ["user.timezone", "scheduler.enabled", "app.log_level", "knowledge.sources"],
    )
    def test_global_only_block_goes_to_global(self, path):
        assert target_of(path) == "global"

    def test_entry_for_global_path_has_no_agent_id(self):
        entry = OverrideEntry.for_target("anacleto", "user.timezone", "UTC")

        assert entry.target == "global"
        assert entry.agent_id is None

    def test_entry_for_agent_path_carries_agent_id(self):
        entry = OverrideEntry.for_target("anacleto", "llm.model", "x")

        assert entry.target == "agente"
        assert entry.agent_id == "anacleto"


class TestEntryValidation:
    def test_agent_target_without_agent_id_is_programming_error(self):
        with pytest.raises(ValueError, match="agent_id"):
            OverrideEntry(target="agente", agent_id=None, path="llm.model", value="x")

    def test_global_target_with_agent_id_is_programming_error(self):
        with pytest.raises(ValueError, match="agent_id"):
            OverrideEntry(target="global", agent_id="a", path="user.timezone", value="x")

    @pytest.mark.parametrize("path", ["", ".", "llm.", ".model", "llm..model"])
    def test_path_with_empty_segments_is_rejected(self, path):
        with pytest.raises(ValueError, match="path"):
            OverrideEntry(target="global", agent_id=None, path=path, value=1)

    def test_value_is_copied_when_creating_entry(self):
        value = {"enabled": False}
        entry = _agent("a", "memories.consolidation", value)
        value["enabled"] = True  # el llamador muta lo que pasó

        assert entry.value == {"enabled": False}


class TestLayersWithSingleMergeEngine:
    def test_entry_materializes_as_nested_dict(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "gpt-5-mini"), None)

        assert store.agent_layer("a") == {"llm": {"model": "gpt-5-mini"}}

    def test_same_path_twice_last_wins(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.temperature", 0.3), None)
        store.add(_agent("a", "llm.temperature", 0.9), None)

        assert store.agent_layer("a") == {"llm": {"temperature": 0.9}}

    def test_dict_with_dict_merges(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), None)
        store.add(_agent("a", "llm", {"temperature": 0.3}), None)

        assert store.agent_layer("a") == {"llm": {"model": "x", "temperature": 0.3}}

    def test_list_replaces_whole(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "tools.pinned", ["delegate", "memory"]), None)
        store.add(_agent("a", "tools.pinned", ["scheduler"]), None)

        assert store.agent_layer("a") == {"tools": {"pinned": ["scheduler"]}}

    def test_none_overrides_whole_block(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "transcription", {"provider": "groq"}), None)
        store.add(_agent("a", "transcription", None), None)

        assert store.agent_layer("a") == {"transcription": None}

    def test_scalar_over_dict_is_config_error(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), None)

        with pytest.raises(ConfigError, match="Conflicto de tipos"):
            store.add(_agent("a", "llm", "gpt"), None)

    def test_adding_conflicting_entry_leaves_store_intact(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), None)
        warning = PendingWarning("a", "telegram", "1", "texto")

        with pytest.raises(ConfigError):
            store.add(_agent("a", "llm", "gpt"), warning)

        assert store.agent_layer("a") == {"llm": {"model": "x"}}
        assert store.take_warnings() == []  # el aviso de la entrada rechazada tampoco entró

    def test_global_and_per_agent_layers_do_not_mix(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "ma"), None)
        store.add(_agent("b", "llm.model", "mb"), None)
        store.add(_agent("a", "user.timezone", "UTC"), None)

        assert store.global_layer() == {"user": {"timezone": "UTC"}}
        assert store.layers_per_agent() == {
            "a": {"llm": {"model": "ma"}},
            "b": {"llm": {"model": "mb"}},
        }
        assert store.agent_layer("b") == {"llm": {"model": "mb"}}

    def test_agent_without_entries_has_empty_layer(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "ma"), None)

        assert store.agent_layer("otro") == {}  # hay entradas de OTRO agente, no de este
        assert store.global_layer() == {}


class TestWithIsPure:
    def test_with_returns_candidate_without_touching_original(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), None)

        candidate = store.with_(_agent("a", "llm.temperature", 0.3))

        assert candidate.agent_layer("a") == {"llm": {"model": "x", "temperature": 0.3}}
        assert store.agent_layer("a") == {"llm": {"model": "x"}}

    def test_with_does_not_share_state_with_original(self):
        store = RuntimeOverrides()
        candidate = store.with_(_agent("a", "llm.model", "x"))

        candidate.add(_agent("a", "llm.temperature", 0.3), None)

        assert store.agent_layer("a") == {}

    def test_with_does_not_carry_over_original_warnings(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), PendingWarning("a", "telegram", "1", "t"))

        candidate = store.with_(_agent("a", "llm.temperature", 0.3))

        assert candidate.take_warnings() == []
        assert len(store.take_warnings()) == 1


class TestDefensiveCopies:
    def test_mutating_returned_layer_does_not_touch_store(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "memories.consolidation", {"enabled": False}), None)

        layer = store.agent_layer("a")
        layer["memories"]["consolidation"]["enabled"] = True

        assert store.agent_layer("a") == {"memories": {"consolidation": {"enabled": False}}}

    def test_loader_that_pops_from_layer_does_not_empty_store(self):
        # Regresión: load_global_config hace `knowledge_raw.pop("sources")` sobre el dict
        # mergeado, y deep_merge pone el valor del override POR REFERENCIA.
        sources = [{"id": "docs", "type": "document"}]
        store = RuntimeOverrides()
        store.add(OverrideEntry.for_target("a", "knowledge", {"sources": sources}), None)

        store.global_layer()["knowledge"].pop("sources")

        assert store.global_layer() == {"knowledge": {"sources": sources}}

    def test_mutating_global_layer_does_not_touch_agents_nor_vice_versa(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "user.timezone", "UTC"), None)
        store.add(_agent("a", "llm.model", "x"), None)

        store.layers_per_agent()["a"]["llm"]["model"] = "pisado"
        store.global_layer()["user"]["timezone"] = "pisado"

        assert store.agent_layer("a") == {"llm": {"model": "x"}}
        assert store.global_layer() == {"user": {"timezone": "UTC"}}


class TestPathsRuntime:
    def test_are_agent_overridden_leaves_plus_global_ones(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), None)
        store.add(_agent("a", "user.timezone", "UTC"), None)

        assert store.paths_runtime("a") == frozenset({"llm.model", "user.timezone"})

    def test_block_expands_to_its_leaves(self):
        store = RuntimeOverrides()
        store.add(
            _agent("a", "memories.consolidation", {"enabled": False, "schedule": "0 4 * * *"}),
            None,
        )

        assert store.paths_runtime("a") == frozenset(
            {"memories.consolidation.enabled", "memories.consolidation.schedule"}
        )

    def test_list_and_none_are_leaves(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "tools.pinned", ["delegate"]), None)
        store.add(_agent("a", "transcription", None), None)

        assert store.paths_runtime("a") == frozenset({"tools.pinned", "transcription"})

    def test_does_not_include_overrides_for_other_agent(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "ma"), None)
        store.add(_agent("b", "llm.temperature", 0.3), None)
        store.add(_agent("b", "user.timezone", "UTC"), None)

        assert store.paths_runtime("a") == frozenset({"llm.model", "user.timezone"})
        assert store.paths_runtime("b") == frozenset({"llm.temperature", "user.timezone"})

    def test_store_with_other_agent_entries_marks_nothing_for_agent_without(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "ma"), None)

        assert store.paths_runtime("sin-entradas") == frozenset()


class TestDiscardAll:
    def test_returns_one_line_per_entry_in_insertion_order(self):
        store = RuntimeOverrides()
        store.add(_agent("anacleto", "llm.model", "x"), None)
        store.add(_agent("anacleto", "user.timezone", "Europe/Madrid"), None)

        assert store.discard_all() == [
            "anacleto: llm.model = 'x'",
            "global: user.timezone = 'Europe/Madrid'",
        ]

    def test_empties_entries_and_warnings(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), PendingWarning("a", "telegram", "1", "t"))
        store.add(_agent("a", "user.timezone", "UTC"), None)

        store.discard_all()

        assert store.agent_layer("a") == {}
        assert store.global_layer() == {}
        assert store.paths_runtime("a") == frozenset()
        assert store.take_warnings() == []

    def test_without_entries_returns_empty_list(self):
        assert RuntimeOverrides().discard_all() == []

    def test_is_idempotent(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), None)

        assert len(store.discard_all()) == 1
        assert store.discard_all() == []

    def test_store_stays_usable_after_discard(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), None)
        store.discard_all()

        store.add(_agent("a", "llm.model", "y"), None)

        assert store.agent_layer("a") == {"llm": {"model": "y"}}


class TestPendingWarnings:
    def test_take_warnings_returns_and_empties_them(self):
        store = RuntimeOverrides()
        a1 = PendingWarning("a", "telegram", "1", "uno")
        a2 = PendingWarning("a", "telegram", "2", "dos")
        store.add(_agent("a", "llm.model", "x"), a1)
        store.add(_agent("a", "llm.temperature", 0.3), a2)

        assert store.take_warnings() == [a1, a2]
        assert store.take_warnings() == []

    def test_entry_without_warning_registers_none(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), None)

        assert store.take_warnings() == []

    def test_warning_carries_origin_chat(self):
        store = RuntimeOverrides()
        store.add(_agent("a", "llm.model", "x"), PendingWarning("a", "telegram", "123", "listo"))

        (warning,) = store.take_warnings()

        assert (warning.agent_id, warning.channel, warning.chat_id, warning.text) == (
            "a",
            "telegram",
            "123",
            "listo",
        )
