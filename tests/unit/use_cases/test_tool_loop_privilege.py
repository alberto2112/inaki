"""Enforcement de tools privilegiadas en el tool loop (feature ``config-set-efimero``).

La tool DECLARA ``requires_operator``, el canal DECIDE ``is_operator`` y el
kernel HACE CUMPLIR: ``run_tool_loop`` rechaza una privilegiada en un turno sin
operador ANTES de ejecutarla. La ejecución es la única puerta que nadie esquiva
(el page-in deja llamar cualquier tool del registry aunque el routing no la muestre).
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from inaki.kernel._tool_loop import run_tool_loop
from inaki.kernel.domain.tool_privilege import (
    PRIVILEGE_REJECTION as _PRIVILEGE_REJECTION,
    privilege_rejection as _privilege_rejection,
)
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ToolResult
from inaki.shared.message import Message, Role


def _call(name: str, call_id: str = "c1", **args: Any) -> dict:
    return {"id": call_id, "function": {"name": name, "arguments": json.dumps(args)}}


def _executor(privileged: set[str], *, protected: dict[str, set[str]] | None = None) -> MagicMock:
    """``privilegiadas``: tools enteras. ``protegidas``: ``{tool: {operaciones}}`` — el
    veredicto depende de la operación que viaja en los kwargs de la llamada."""
    protected = protected or {}
    tools = MagicMock()
    tools.requires_operator.side_effect = lambda name, kwargs: (
        name in privileged or kwargs.get("operation") in protected.get(name, set())
    )
    tools.operation_of.side_effect = lambda name, kwargs: kwargs.get("operation")
    tools.execute = AsyncMock(
        side_effect=lambda name, args, *, operator: ToolResult(
            tool_name=name, output="hecho", success=True
        )
    )
    return tools


def _llm(*answers: LLMResponse) -> MagicMock:
    llm = MagicMock()
    llm.thinking_active = False
    llm.complete = AsyncMock(side_effect=list(answers))
    return llm


async def _run(llm, tools, *, operator_turn: bool | None = None, **extra) -> str:
    kwargs: dict[str, Any] = {} if operator_turn is None else {"operator_turn": operator_turn}
    return await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=[Message(role=Role.USER, content="hola")],
        system_prompt="sp",
        tool_schemas=extra.pop("tool_schemas", [{"function": {"name": "config_set"}}]),
        max_iterations=extra.pop("max_iterations", 6),
        circuit_breaker_threshold=extra.pop("circuit_breaker_threshold", 3),
        agent_id="a",
        **kwargs,
        **extra,
    )


async def test_privileged_without_operator_does_not_execute_and_rejects():
    tools = _executor({"config_set"})
    llm = _llm(
        LLMResponse(text_blocks=[], tool_calls=[_call("config_set")]),
        LLMResponse.of_text("eso lo pide el operador"),
    )
    tool_trace: list[Message] = []

    response = await _run(llm, tools, operator_turn=False, tool_trace=tool_trace)

    assert response == "eso lo pide el operador"
    tools.execute.assert_not_called()
    results = [m for m in tool_trace if m.role == Role.TOOL]
    assert [m.content for m in results] == [_privilege_rejection("config_set", None)]
    assert "NO la vuelvas a llamar" in _PRIVILEGE_REJECTION


async def test_default_is_without_operator():
    """Sin el kwarg el turno NO es de operador: todo camino sin canal falla cerrado."""
    tools = _executor({"config_set"})
    llm = _llm(
        LLMResponse(text_blocks=[], tool_calls=[_call("config_set")]),
        LLMResponse.of_text("fin"),
    )

    await _run(llm, tools)

    tools.execute.assert_not_called()


async def test_privileged_with_operator_executes():
    tools = _executor({"config_set"})
    llm = _llm(
        LLMResponse(text_blocks=[], tool_calls=[_call("config_set")]),
        LLMResponse.of_text("listo"),
    )

    response = await _run(llm, tools, operator_turn=True)

    assert response == "listo"
    tools.execute.assert_awaited_once_with("config_set", {}, operator=True)


async def test_common_tool_executes_without_operator():
    tools = _executor({"config_set"})
    llm = _llm(
        LLMResponse(text_blocks=[], tool_calls=[_call("web_search")]),
        LLMResponse.of_text("listo"),
    )

    await _run(llm, tools, operator_turn=False, tool_schemas=[])

    tools.execute.assert_awaited_once_with("web_search", {}, operator=False)


async def test_rejection_is_non_retryable_and_opens_circuit_breaker():
    """Tres intentos de la privilegiada abren el breaker: la 4ª llamada ya no
    llega ni al chequeo de privilegio (CIRCUIT OPEN)."""
    tools = _executor({"config_set"})
    llm = _llm(
        *[LLMResponse(text_blocks=[], tool_calls=[_call("config_set", f"c{i}")]) for i in range(4)],
        LLMResponse.of_text("me rindo"),
    )
    tool_trace: list[Message] = []

    await _run(
        llm,
        tools,
        operator_turn=False,
        tool_trace=tool_trace,
        circuit_breaker_threshold=3,
        max_iterations=10,
    )

    tools.execute.assert_not_called()
    contents = [m.content for m in tool_trace if m.role == Role.TOOL]
    assert contents[:3] == [_privilege_rejection("config_set", None)] * 3
    assert contents[3].startswith("CIRCUIT OPEN")


async def test_rejection_is_persisted_via_persist_message():
    tools = _executor({"config_set"})
    llm = _llm(
        LLMResponse(text_blocks=[], tool_calls=[_call("config_set")]),
        LLMResponse.of_text("fin"),
    )
    persisted: list[Message] = []

    async def persist(msg: Message) -> None:
        persisted.append(msg)

    await _run(llm, tools, operator_turn=False, persist_message=persist)

    tool_msgs = [m for m in persisted if m.role == Role.TOOL]
    assert [m.content for m in tool_msgs] == [_privilege_rejection("config_set", None)]
    assert tool_msgs[0].tool_call_id == "c1"


async def test_page_in_does_not_skip_check():
    """La tool no está en el set visible (el routing no la mostró) pero existe en el
    registry: el page-in la agrega al set y aun así el chequeo la rechaza."""
    tools = _executor({"config_set"})
    llm = _llm(
        LLMResponse(text_blocks=[], tool_calls=[_call("config_set")]),
        LLMResponse.of_text("fin"),
    )
    paged_schema = {"function": {"name": "config_set"}}
    visible: list[dict] = [{"function": {"name": "otra"}}]

    await _run(
        llm,
        tools,
        operator_turn=False,
        tool_schemas=visible,
        page_in_schemas=[paged_schema],
    )

    # el page-in SÍ ocurrió: la 2ª llamada al LLM ya ve el schema de la tool...
    assert paged_schema in llm.complete.call_args_list[1].kwargs["tools"]
    # ...y aun así la ejecución quedó rechazada.
    tools.execute.assert_not_called()


async def test_rejection_traces():
    tools = _executor({"config_set"})
    llm = _llm(
        LLMResponse(text_blocks=[], tool_calls=[_call("config_set")]),
        LLMResponse.of_text("fin"),
    )
    events: list[tuple[str, dict]] = []
    tracer = MagicMock()
    tracer.trace.side_effect = lambda event, **fields: events.append((event, fields))

    await _run(llm, tools, operator_turn=False, tracer=tracer)

    result = [c for e, c in events if e == "tool.result"]
    assert len(result) == 1
    assert result[0]["tool"] == "config_set"
    assert result[0]["success"] is False
    assert result[0]["output"] == _privilege_rejection("config_set", None)


def test_rejection_message_does_not_know_channel_concepts():
    """``kernel-limpio``: "privado" es un concepto del canal (en REST el operador no está en
    un chat privado). El kernel solo sabe que el turno no es de operador."""
    for text in (
        _PRIVILEGE_REJECTION.lower(),
        _privilege_rejection("config", "set").lower(),
        _privilege_rejection("config_set", None).lower(),
    ):
        assert "privad" not in text and "private" not in text
        assert "operador" in text
    assert "NO la vuelvas a llamar" in _PRIVILEGE_REJECTION


# -- privilegio por operación ----------------------------------------------------------


def test_rejection_names_operation_if_any():
    with_operation = _privilege_rejection("config", "set")
    without_operation = _privilege_rejection("config", None)

    assert "'set'" in with_operation and "'config'" in with_operation
    assert "'config'" in without_operation and "'set'" not in without_operation
    assert (
        "NO la vuelvas a llamar" in with_operation and "NO la vuelvas a llamar" in without_operation
    )


async def test_kernel_passes_kwargs_to_verdict():
    tools = _executor(set(), protected={"config": {"set"}})
    llm = _llm(
        LLMResponse(text_blocks=[], tool_calls=[_call("config", operation="get")]),
        LLMResponse.of_text("fin"),
    )

    await _run(llm, tools, operator_turn=False, tool_schemas=[])

    tools.requires_operator.assert_called_once_with("config", {"operation": "get"})


async def test_protected_operation_without_operator_is_rejected_naming_it():
    tools = _executor(set(), protected={"config": {"set"}})
    llm = _llm(
        LLMResponse(
            text_blocks=[], tool_calls=[_call("config", operation="set", path="llm.model")]
        ),
        LLMResponse.of_text("eso lo pide el operador"),
    )
    tool_trace: list[Message] = []

    await _run(llm, tools, operator_turn=False, tool_schemas=[], tool_trace=tool_trace)

    tools.execute.assert_not_called()
    results = [m.content for m in tool_trace if m.role == Role.TOOL]
    assert results == [_privilege_rejection("config", "set")]
    assert "'set'" in results[0]


async def test_unlocked_operation_executes_without_operator():
    tools = _executor(set(), protected={"config": {"set"}})
    llm = _llm(
        LLMResponse(text_blocks=[], tool_calls=[_call("config", operation="list", prefix="llm")]),
        LLMResponse.of_text("listo"),
    )

    response = await _run(llm, tools, operator_turn=False, tool_schemas=[])

    assert response == "listo"
    tools.execute.assert_awaited_once_with(
        "config", {"operation": "list", "prefix": "llm"}, operator=False
    )


async def test_protected_operation_with_operator_executes():
    tools = _executor(set(), protected={"config": {"set"}})
    llm = _llm(
        LLMResponse(
            text_blocks=[],
            tool_calls=[_call("config", operation="set", path="llm.model", value="x")],
        ),
        LLMResponse.of_text("listo"),
    )

    await _run(llm, tools, operator_turn=True, tool_schemas=[])

    tools.execute.assert_awaited_once_with(
        "config", {"operation": "set", "path": "llm.model", "value": "x"}, operator=True
    )
