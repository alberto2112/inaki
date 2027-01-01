"""Lo que un dispositivo declara: qué se acepta, qué se ignora y por qué."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from inaki.channels.gateway.toolsets import (
    MAX_WAIT_SECONDS,
    AgentGrant,
    InvalidDeclarationError,
    TimeoutArg,
    Toolset,
    parse_declaration,
    parse_tools,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _raw(**changes: Any) -> dict[str, Any]:
    base = {
        "name": "fridge_temperature",
        "description": "Read the temperature of the fridge.",
        "parameters": {"type": "object", "properties": {"shelf": {"type": "integer"}}},
    }
    return {**base, **changes}


def _object(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties}


@pytest.mark.parametrize("name", ["toolset_android.json", "toolset_computer.json"])
def test_what_the_apps_declare_is_accepted_whole(name: str) -> None:
    raw = json.loads((FIXTURES / name).read_text())

    accepted, ignored = parse_tools(raw)

    assert ignored == []
    assert [tool.to_json() for tool in accepted.values()] == [
        {**tool, "retryable_errors": sorted(tool["retryable_errors"])} for tool in raw
    ]


def test_the_minimum_is_a_name_a_description_and_the_parameters() -> None:
    tool = parse_declaration(_raw(from_a_newer_app=True))

    assert (tool.result, tool.timeout_seconds, tool.timeout_arg) == ("json", 30.0, None)
    assert (tool.interruptible, tool.shareable) == (False, False)
    assert tool.retryable_errors == frozenset()


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"name": "Shell"}, "invalid_name"),
        ({"name": "a b"}, "invalid_name"),
        ({"name": "x\n"}, "invalid_name"),
        ({"name": "x" * 65}, "invalid_name"),
        ({"name": None}, "invalid_name"),
        ({"description": " "}, "invalid_description"),
        ({"description": "x" * 4001}, "invalid_description"),
        ({"description": "\ud800"}, "invalid_description"),
        ({"routing_keywords": 3}, "invalid_routing_keywords"),
        ({"parameters": None}, "invalid_parameters"),
        ({"parameters": {"type": "string"}}, "invalid_parameters"),
        ({"parameters": _object(x={"type": "str"})}, "invalid_parameters"),
        ({"parameters": _object(x="string")}, "invalid_parameters"),
        ({"parameters": _object(x={"type": "array"})}, "invalid_parameters"),
        ({"parameters": _object(x={"$ref": "#/x"})}, "invalid_parameters"),
        (
            {"parameters": _object(x={"type": "number", "maximum": float("nan")})},
            "invalid_parameters",
        ),
        ({"parameters": _object(**{"a b": {"type": "string"}})}, "invalid_parameters"),
        ({"parameters": {**_object(), "required": ["x"]}}, "invalid_parameters"),
        ({"parameters": _object(x={"not": {"$ref": "#/x"}})}, "invalid_parameters"),
        ({"parameters": {**_object(), "anyOf": [{"type": "object"}]}}, "invalid_parameters"),
        ({"parameters": {**_object(), "not": {"type": "object"}}}, "invalid_parameters"),
        ({"parameters": {**_object(), "enum": [{}]}}, "invalid_parameters"),
        ({"parameters": _object(x={"description": "x" * 17000})}, "parameters_too_large"),
        ({"parameters": _object(owner={"type": "string"})}, "reserved_argument"),
        ({"parameters": _object(device={"type": "string"})}, "reserved_argument"),
        ({"parameters": _object(question={"type": "string"})}, "reserved_argument"),
        ({"result": "video"}, "invalid_result"),
        ({"timeout_seconds": 0}, "invalid_timeout"),
        ({"timeout_seconds": True}, "invalid_timeout"),
        ({"timeout_seconds": float("inf")}, "invalid_timeout"),
        ({"timeout_seconds": 10**400}, "invalid_timeout"),
        ({"timeout_arg": {"name": "other"}}, "invalid_timeout_arg"),
        ({"timeout_arg": {"name": ["shelf"]}}, "invalid_timeout_arg"),
        ({"retryable_errors": "all"}, "invalid_retryable_errors"),
        ({"shareable": "yes"}, "invalid_flag"),
    ],
)
def test_a_bad_declaration_is_refused_with_its_reason(changes: dict[str, Any], reason: str) -> None:
    with pytest.raises(InvalidDeclarationError) as caught:
        parse_declaration(_raw(**changes))
    assert str(caught.value) == reason


def test_a_schema_too_deep_is_refused() -> None:
    schema: dict[str, Any] = {"type": "string"}
    for _ in range(20):
        schema = {"type": "array", "items": schema}
    with pytest.raises(InvalidDeclarationError):
        parse_declaration(_raw(parameters=_object(x=schema)))


def test_one_bad_tool_does_not_cost_the_others() -> None:
    accepted, ignored = parse_tools([_raw(), _raw(), _raw(name="Bad"), 7])

    assert list(accepted) == ["fridge_temperature"]
    assert ignored == [
        {"name": "fridge_temperature", "reason": "duplicate_name"},
        {"name": "Bad", "reason": "invalid_name"},
        {"name": None, "reason": "invalid_declaration"},
    ]


def test_the_wait_adds_the_argument_and_has_a_ceiling() -> None:
    tool = parse_declaration(
        _raw(timeout_seconds=100, timeout_arg={"name": "shelf", "default": 20})
    )

    assert tool.timeout_arg == TimeoutArg("shelf", 20.0)
    assert tool.wait({"shelf": 300}) == 400
    assert tool.wait({}) == tool.wait({"shelf": "x"}) == tool.wait({"shelf": -5}) == 120
    assert tool.wait({"shelf": 1200}) == MAX_WAIT_SECONDS
    assert parse_declaration(_raw(timeout_seconds=10**9)).wait({}) == MAX_WAIT_SECONDS


def test_a_toolset_survives_being_saved() -> None:
    tools, _ = parse_tools([_raw(timeout_arg={"name": "shelf", "default": 1}, shareable=True)])
    toolset = Toolset("fridge", tools, {"dev": AgentGrant(frozenset({"fridge_temperature"}), True)})

    assert Toolset.from_json(json.loads(json.dumps(toolset.to_json()))) == toolset
