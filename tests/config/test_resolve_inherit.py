"""Tests del primitivo resolve_inherit (merge de inherit por bloque, pre-pydantic)."""

from inaki.config.loader import resolve_inherit


def test_inherit_true_inherits_whole_block() -> None:
    parent = {"llm": {"provider": "openrouter", "model": "gpt-x", "temperature": 0.7}}
    child = {"llm": {"inherit": True}}

    result = resolve_inherit(child, parent)

    assert result == {"llm": {"provider": "openrouter", "model": "gpt-x", "temperature": 0.7}}


def test_inherit_true_with_field_override() -> None:
    parent = {"llm": {"provider": "openrouter", "model": "gpt-x", "temperature": 0.7}}
    child = {"llm": {"inherit": True, "model": "gpt-y"}}

    result = resolve_inherit(child, parent)

    assert result == {"llm": {"provider": "openrouter", "model": "gpt-y", "temperature": 0.7}}


def test_inherit_false_does_not_inherit() -> None:
    parent = {"llm": {"provider": "openrouter", "model": "gpt-x"}}
    child = {"llm": {"inherit": False, "model": "gpt-z"}}

    result = resolve_inherit(child, parent)

    assert result == {"llm": {"model": "gpt-z"}}


def test_block_without_inherit_does_not_inherit() -> None:
    parent = {"llm": {"provider": "openrouter", "model": "gpt-x"}}
    child = {"llm": {"model": "gpt-z"}}

    result = resolve_inherit(child, parent)

    assert result == {"llm": {"model": "gpt-z"}}


def test_inherit_true_with_nested_override() -> None:
    parent = {
        "memories": {
            "consolidation": {"enabled": True, "delay_seconds": 60},
            "reconciliation": {"enabled": True},
        }
    }
    child = {
        "memories": {
            "inherit": True,
            "consolidation": {"delay_seconds": 120},
        }
    }

    result = resolve_inherit(child, parent)

    assert result == {
        "memories": {
            "consolidation": {"enabled": True, "delay_seconds": 120},
            "reconciliation": {"enabled": True},
        }
    }


def test_inherit_strip_always_applies() -> None:
    parent = {"llm": {"provider": "openrouter"}}
    child = {"llm": {"inherit": True}, "channels": {"inherit": False, "telegram": {}}}

    result = resolve_inherit(child, parent)

    for block in result.values():
        assert "inherit" not in block


def test_non_dict_blocks_pass_intact() -> None:
    parent = {"name": "padre"}
    child = {"name": "hijo", "delegation": {"inherit": True}}

    result = resolve_inherit(child, parent)

    assert result["name"] == "hijo"
    assert result["delegation"] == {}


def test_parent_without_block_inherits_empty_plus_override() -> None:
    parent: dict = {}
    child = {"llm": {"inherit": True, "model": "gpt-z"}}

    result = resolve_inherit(child, parent)

    assert result == {"llm": {"model": "gpt-z"}}
