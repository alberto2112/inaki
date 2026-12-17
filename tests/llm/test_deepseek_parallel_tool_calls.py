"""Parallel tool calls in ``DeepSeekProvider`` (DeepSeek-V4.1-Flash-1214).

Since the 2026-12-14 checkpoint the model returns several independent
``tool_calls`` in a single response. The Chat Completions API requires one
``tool`` message per call with a matching ``tool_call_id`` and rejects duplicate
IDs, and the kernel's tool loop does ``tools.execute(name, **kwargs)`` with the
decoded arguments. The adapter normalizes each call so that the kernel always
receives a usable, protocol-safe list:

  - every call keeps its order and gets a non-empty id, unique in the response;
  - ``function.arguments`` is always a JSON string encoding an object.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

from inaki.llm.base import ResolvedLLMConfig
from inaki.llm.deepseek import DeepSeekProvider, _parse_dsml_tool_calls
from inaki.shared.message import Message, Role

DSML_ONE = (
    "<｜｜DSML｜｜tool_calls>\n"
    '<｜｜DSML｜｜invoke name="web_search">\n'
    '<｜｜DSML｜｜parameter name="query" string="true">clima</｜｜DSML｜｜parameter>\n'
    "</｜｜DSML｜｜invoke>\n"
    "</｜｜DSML｜｜tool_calls>"
)


def _cfg() -> ResolvedLLMConfig:
    return ResolvedLLMConfig(
        provider="deepseek",
        model="deepseek-flash",
        temperature=0.7,
        max_tokens=1024,
        api_key="sk-test",
    )


def _client_returning(message: dict) -> AsyncMock:
    resp = MagicMock()
    resp.json.return_value = {"choices": [{"message": message, "finish_reason": "tool_calls"}]}
    resp.raise_for_status = MagicMock()
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.__aexit__.return_value = None
    client.post.return_value = resp
    return client


async def _complete(message: dict) -> list[dict]:
    provider = DeepSeekProvider(_cfg())
    client = _client_returning(message)
    with patch("inaki.llm.openai_compatible.httpx.AsyncClient", return_value=client):
        result = await provider.complete([Message(role=Role.USER, content="hola")], "sys")
    return result.tool_calls


def _call(call_id: str | None, name: str, arguments: object, index: int) -> dict:
    tc: dict = {
        "index": index,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }
    if call_id is not None:
        tc["id"] = call_id
    return tc


async def test_parallel_calls_are_all_returned_in_order() -> None:
    calls = await _complete(
        {
            "content": None,
            "tool_calls": [
                _call("call_a", "web_search", '{"query": "clima"}', 0),
                _call("call_b", "read_file", '{"path": "notas.md"}', 1),
                _call("call_c", "memory_search", '{"q": "Ana"}', 2),
            ],
        }
    )

    assert [tc["id"] for tc in calls] == ["call_a", "call_b", "call_c"]
    assert [tc["function"]["name"] for tc in calls] == ["web_search", "read_file", "memory_search"]
    assert json.loads(calls[1]["function"]["arguments"]) == {"path": "notas.md"}


async def test_missing_or_empty_ids_get_unique_ids() -> None:
    calls = await _complete(
        {
            "tool_calls": [
                _call(None, "web_search", "{}", 0),
                _call("", "read_file", "{}", 1),
            ]
        }
    )

    ids = [tc["id"] for tc in calls]
    assert all(ids)
    assert len(set(ids)) == 2


async def test_duplicate_ids_in_one_response_are_made_unique() -> None:
    calls = await _complete(
        {
            "tool_calls": [
                _call("call_x", "web_search", "{}", 0),
                _call("call_x", "read_file", "{}", 1),
            ]
        }
    )

    assert calls[0]["id"] == "call_x"
    assert calls[1]["id"] != "call_x"
    assert calls[1]["id"]


async def test_arguments_always_encode_a_json_object() -> None:
    calls = await _complete(
        {
            "tool_calls": [
                _call("c1", "a", {"k": 1}, 0),  # already decoded
                _call("c2", "b", "null", 1),  # valid JSON, not an object
                _call("c3", "c", "[1, 2]", 2),  # valid JSON, not an object
                _call("c4", "d", None, 3),  # missing
                _call("c5", "e", "", 4),  # empty
                _call("c6", "f", '{"k": ', 5),  # truncated JSON
            ]
        }
    )

    decoded = [json.loads(tc["function"]["arguments"]) for tc in calls]
    assert decoded == [{"k": 1}, {}, {}, {}, {}, {}]


def test_dsml_ids_are_not_reused_across_responses() -> None:
    """The API rejects duplicate tool_call ids: two DSML recoveries in the same
    conversation must not both produce ``call_dsml_0``."""
    first = _parse_dsml_tool_calls(DSML_ONE)[0]["id"]
    second = _parse_dsml_tool_calls(DSML_ONE)[0]["id"]

    assert first != second
