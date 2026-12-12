"""Guard del motor único de merge de capas (``core/domain/config_merge.py``).

Cada caso de la tabla de semántica del módulo tiene su test acá: esta es la
definición ejecutable de qué significa "mergear capas" en todo el sistema —
carril de carga, carril de edición del setup TUI y sub-agentes efímeros.
"""

from __future__ import annotations

import pytest

from inaki.config.merge import (
    SENTINEL_DELETE,
    Layer,
    deep_merge,
    merge_layers,
    resolver_inherit,
)
from inaki.shared.errors import ConfigError

# ---------------------------------------------------------------------------
# Tabla de semántica
# ---------------------------------------------------------------------------


def test_dict_with_dict_merge_recursively() -> None:
    base = {"llm": {"provider": "groq", "model": "viejo", "temperature": 0.7}}
    override = {"llm": {"model": "nuevo"}}

    assert deep_merge(base, override) == {
        "llm": {"provider": "groq", "model": "nuevo", "temperature": 0.7}
    }


def test_key_missing_in_override_is_inherited() -> None:
    assert deep_merge({"a": 1, "b": 2}, {"b": 3}) == {"a": 1, "b": 3}


def test_lists_replaced_whole_never_concatenated() -> None:
    """Footgun documentado: una capa que redefine la lista pierde la anterior."""
    base = {"knowledge": {"sources": [{"id": "a"}, {"id": "b"}]}}
    override = {"knowledge": {"sources": [{"id": "c"}]}}

    assert deep_merge(base, override)["knowledge"]["sources"] == [{"id": "c"}]


def test_explicit_none_overrides_because_it_disables() -> None:
    assert deep_merge({"transcription": {"provider": "groq"}}, {"transcription": None}) == {
        "transcription": None
    }


def test_none_in_base_does_not_prevent_enabling_block() -> None:
    assert deep_merge({"transcription": None}, {"transcription": {"provider": "groq"}}) == {
        "transcription": {"provider": "groq"}
    }


def test_sentinel_deletes_key() -> None:
    assert deep_merge({"a": 1, "b": 2}, {"b": SENTINEL_DELETE}) == {"a": 1}


def test_sentinel_on_missing_key_is_noop() -> None:
    assert deep_merge({"a": 1}, {"z": SENTINEL_DELETE}) == {"a": 1}


def test_does_not_mutate_arguments() -> None:
    base = {"llm": {"model": "viejo"}}
    override = {"llm": {"model": "nuevo"}}

    deep_merge(base, override)

    assert base == {"llm": {"model": "viejo"}}
    assert override == {"llm": {"model": "nuevo"}}


# ---------------------------------------------------------------------------
# Conflicto de forma — lo que antes pasaba en silencio
# ---------------------------------------------------------------------------


def test_scalar_overriding_block_is_error_with_path() -> None:
    with pytest.raises(ConfigError, match="llm.model"):
        deep_merge({"llm": {"model": {"nombre": "x"}}}, {"llm": {"model": "gpt"}})


def test_block_overriding_scalar_is_error_with_path() -> None:
    with pytest.raises(ConfigError, match="llm.model"):
        deep_merge({"llm": {"model": "gpt"}}, {"llm": {"model": {"nombre": "x"}}})


def test_new_key_is_never_conflict() -> None:
    """Solo hay conflicto si la clave YA existía con otra forma."""
    assert deep_merge({"a": 1}, {"b": {"c": 2}}) == {"a": 1, "b": {"c": 2}}


def test_list_overriding_list_is_not_conflict() -> None:
    assert deep_merge({"a": [1, 2]}, {"a": [3]}) == {"a": [3]}


# ---------------------------------------------------------------------------
# merge_capas — orden y procedencia
# ---------------------------------------------------------------------------


def test_global_is_base_and_rest_completes_or_overrides() -> None:
    """La invariante del sistema: global.yaml arranca, las siguientes completan."""
    result = merge_layers(
        [
            Layer("global", {"llm": {"provider": "groq", "model": "base"}, "app": {"name": "I"}}),
            Layer("agent", {"llm": {"model": "override"}}),
        ]
    )

    assert result.data == {
        "llm": {"provider": "groq", "model": "override"},
        "app": {"name": "I"},
    }


def test_provenance_says_which_layer_each_leaf_came_from() -> None:
    result = merge_layers(
        [
            Layer("global", {"llm": {"provider": "groq", "model": "base"}}),
            Layer("agent", {"llm": {"model": "override"}}),
        ]
    )

    assert result.provenance["llm.provider"] == "global"
    assert result.provenance["llm.model"] == "agent"


def test_provenance_records_last_layer_that_wrote() -> None:
    result = merge_layers(
        [
            Layer("a", {"x": 1}),
            Layer("b", {"x": 2}),
            Layer("c", {"y": 3}),
        ]
    )

    assert result.provenance == {"x": "b", "y": "c"}


def test_empty_layer_contributes_no_provenance() -> None:
    result = merge_layers([Layer("global", {"a": 1}), Layer("agent", {})])

    assert result.data == {"a": 1}
    assert result.provenance == {"a": "global"}


def test_declared_empty_block_has_provenance() -> None:
    """Declarar `groups: {}` es una decisión del operador, no una ausencia."""
    result = merge_layers([Layer("agent", {"groups": {}})])

    assert result.provenance["groups"] == "agent"


def test_provenance_pruned_when_sentinel_deletes() -> None:
    result = merge_layers(
        [
            Layer("global", {"llm": {"model": "m", "temperature": 0.7}}),
            Layer("agent", {"llm": {"model": SENTINEL_DELETE}}),
        ]
    )

    assert result.data == {"llm": {"temperature": 0.7}}
    assert "llm.model" not in result.provenance
    assert result.provenance["llm.temperature"] == "global"


def test_conflict_names_offending_layer() -> None:
    with pytest.raises(ConfigError, match="agent"):
        merge_layers([Layer("global", {"llm": {"model": "m"}}), Layer("agent", {"llm": "gpt"})])


# ---------------------------------------------------------------------------
# resolver_inherit — herencia opt-in por bloque
# ---------------------------------------------------------------------------


def test_inherit_true_merges_parent_block_under_child_block() -> None:
    child = resolver_inherit(
        {"llm": {"inherit": True, "model": "propio"}},
        {"llm": {"provider": "groq", "model": "del-padre", "temperature": 0.5}},
    )

    assert child == {"llm": {"provider": "groq", "model": "propio", "temperature": 0.5}}


def test_without_inherit_block_stays_as_is() -> None:
    child = resolver_inherit({"llm": {"model": "propio"}}, {"llm": {"provider": "groq"}})

    assert child == {"llm": {"model": "propio"}}


def test_inherit_false_also_strips_key() -> None:
    """``inherit`` es instrucción de merge: nunca debe llegar a un modelo."""
    child = resolver_inherit({"llm": {"inherit": False, "model": "x"}}, {"llm": {"model": "y"}})

    assert child == {"llm": {"model": "x"}}


def test_inherit_against_parent_without_that_block() -> None:
    assert resolver_inherit({"llm": {"inherit": True, "model": "x"}}, {}) == {"llm": {"model": "x"}}


def test_inherit_against_non_dict_parent_block() -> None:
    assert resolver_inherit({"llm": {"inherit": True}}, {"llm": "roto"}) == {"llm": {}}


def test_non_dict_child_values_pass_intact() -> None:
    assert resolver_inherit({"id": "sub", "tools": ["a"]}, {"id": "padre"}) == {
        "id": "sub",
        "tools": ["a"],
    }
