"""``config`` con ``operation: set`` — el contrato que ve el LLM: schema, privilegio y mensajes.

Antes era la tool ``config_set``; se fusionó en ``config`` (privilegio por operación: ``get``
y ``list`` libres, ``set`` solo del operador). El use case real corre con un ``validate``
simulado (base ⊕ capas del store); lo que se prueba acá es la traducción de sus veredictos
al texto de la tool, la decisión de a qué chat se avisa y que la tool SIN dependencias de
escritura se construya de solo lectura.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from inaki.config.merge import deep_merge
from inaki.config.runtime_overrides import RuntimeOverrides
from inaki.config.tools.config_tool import ConfigTool, ConfigWrite
from inaki.config.use_cases.runtime_config import RuntimeConfigUseCase
from inaki.config.use_cases.runtime_overrides import (
    ConstructionRejectedError,
    ManageOverridesUseCase,
)
from inaki.shared.channel_context import ChannelContext
from inaki.shared.errors import ConfigError
from inaki.tools.registry import ToolRegistry

AGENT = "anacleto"
BASE = {
    "llm": {"model": "a", "temperature": 0.7},
    "user": {"timezone": "UTC"},
    "embedding": {"model_dirname": "e5"},
}


class FakeReloader:
    mode = None

    def __init__(self) -> None:
        self.requested = 0

    def was_triggered(self) -> bool:
        return self.requested > 0

    def request_reload_to_apply(self) -> None:
        self.requested += 1


def _tool(
    *,
    validate=None,
    context: ChannelContext | None = None,
    has_outbound=lambda channel: True,
    mode=None,
):
    store = RuntimeOverrides()
    reloader = FakeReloader()
    reloader.mode = mode
    uc = ManageOverridesUseCase(
        agent_id=AGENT,
        overrides=store,
        reloader=reloader,
        validate=validate
        or (lambda c: deep_merge(deep_merge(BASE, c.global_layer()), c.agent_layer(AGENT))),
        fixed_paths=frozenset({"embedding", "embedding.model_dirname"}),
    )
    tool = ConfigTool(
        _read(),
        write=ConfigWrite(uc, get_channel_context=lambda: context, has_outbound=has_outbound),
    )
    return tool, store, reloader


def _read() -> RuntimeConfigUseCase:
    return RuntimeConfigUseCase(
        in_memory_config=BASE, sources={}, secret_paths=frozenset(), paths_runtime=frozenset()
    )


def _read_only() -> ConfigTool:
    return ConfigTool(_read())


def _private(chat: str = "123") -> ChannelContext:
    return ChannelContext(channel_type="telegram", user_id=chat, chat_id=chat)


# -- contrato estático ------------------------------------------------------------


def test_with_write_is_privileged_per_operation_and_named_config():
    tool, _, _ = _tool()

    assert tool.name == "config"
    assert tool.requires_operator is True
    assert tool.operation_param == "operation"
    assert tool.unlocked_operations == frozenset({"get", "list"})


def test_schema_adds_set_and_value_to_read():
    tool, _, _ = _tool()

    schema = tool.parameters_schema
    assert schema["required"] == ["operation"]
    assert schema["properties"]["operation"]["enum"] == ["get", "list", "set"]
    assert set(schema["properties"]) == {"operation", "path", "prefix", "value"}
    assert "null" in schema["properties"]["value"]["type"]


def test_description_is_in_english_free_read_and_set_operator_only():
    tool, _, _ = _tool()

    assert "Operator only" in tool.description
    assert "'set'" in tool.description
    assert "[runtime]" in tool.description
    assert "/reload" in tool.description
    # La lectura sigue descripta: es la misma tool.
    assert "'get'" in tool.description and "'list'" in tool.description
    assert "config_set" not in tool.description


def test_has_multilingual_routing_keywords_for_read_and_change():
    tool, _, _ = _tool()

    assert "qué modelo estás usando" in tool.routing_keywords
    assert "cambiá tu modelo" in tool.routing_keywords
    assert "change your model" in tool.routing_keywords
    assert "mets la température" in tool.routing_keywords


def test_without_write_is_read_only_and_not_privileged():
    tool = _read_only()

    assert tool.requires_operator is False
    assert tool.unlocked_operations == frozenset()
    assert tool.parameters_schema["properties"]["operation"]["enum"] == ["get", "list"]
    assert "value" not in tool.parameters_schema["properties"]
    assert "Operator only" not in tool.description
    assert "'set'" not in tool.description


def test_read_only_schema_does_not_share_state_with_write_schema():
    """El schema es de INSTANCIA: construir una tool con escritura no altera la otra."""
    read_only = _read_only()
    _tool()

    assert read_only.parameters_schema["properties"]["operation"]["enum"] == ["get", "list"]
    assert ConfigTool(_read()).parameters_schema["properties"]["operation"]["enum"] == [
        "get",
        "list",
    ]


def test_both_variants_pass_registry_validation():
    registry = ToolRegistry(AsyncMock())
    with_write, _, _ = _tool()

    registry.register(with_write)
    assert registry.requires_operator("config", {"operation": "set"}) is True
    assert registry.requires_operator("config", {"operation": "get"}) is False
    assert registry.requires_operator("config", {"operation": "list"}) is False
    assert registry.requires_operator("config", {}) is True  # ausente: falla cerrado

    registry.register(_read_only())
    assert registry.requires_operator("config", {"operation": "set"}) is False


async def test_unknown_operation_with_write_lists_the_three():
    tool, _, _ = _tool()

    r = await tool.execute(operation="borrar")

    assert r.success is False and r.retryable is False
    assert r.output == "Unknown operation 'borrar'. Use 'get', 'list' or 'set'."


async def test_without_write_set_does_not_exist():
    r = await _read_only().execute(operation="set", path="llm.model", value="x")

    assert r.success is False and r.retryable is False
    assert r.output == "Unknown operation 'set'. Use 'get' or 'list'."


async def test_set_is_dispatched_with_same_normalization_as_authorization():
    tool, store, _ = _tool()

    r = await tool.execute(operation=" SET ", path="llm.model", value="x")

    assert r.success is True
    assert store.paths_runtime(AGENT) == {"llm.model"}


async def test_get_keeps_working_in_tool_with_write():
    tool, _, _ = _tool()

    r = await tool.execute(operation="get", path="llm.model")

    assert r.success is True and "llm.model = 'a'" in r.output


# -- argumentos --------------------------------------------------------------------


async def test_without_path_fails_without_retry():
    tool, _, reloader = _tool()

    r = await tool.execute(operation="set", value=1)

    assert r.success is False and r.retryable is False
    assert r.output == "'path' is required."
    assert reloader.requested == 0


async def test_without_value_fails_but_null_is_a_value():
    tool, store, reloader = _tool()

    missing = await tool.execute(operation="set", path="llm.model")
    assert missing.success is False
    assert missing.output == "'value' is required (use null to disable)."
    assert reloader.requested == 0

    null = await tool.execute(operation="set", path="llm.model", value=None)
    assert null.success is True
    assert store.paths_runtime(AGENT) == {"llm.model"}


# -- veredictos ----------------------------------------------------------------------


async def test_accepted_states_new_value_the_previous_and_that_it_is_lost():
    tool, store, reloader = _tool(context=_private())

    r = await tool.execute(operation="set", path="llm.model", value="gpt-5-mini")

    assert r.success is True
    assert r.output.startswith("Accepted: llm.model = 'gpt-5-mini' (was 'a').")
    assert "restarts right after this reply" in r.output
    assert "confirmation here" in r.output
    assert "config files" in r.output
    assert "/reload" in r.output
    assert reloader.requested == 1
    assert store.paths_runtime(AGENT) == {"llm.model"}


async def test_without_chat_to_warn_does_not_promise_confirmation():
    tool, store, _ = _tool(context=None)

    r = await tool.execute(operation="set", path="llm.model", value="x")

    assert r.success is True
    assert "confirmation here" not in r.output
    assert store.take_warnings() == []


async def test_registers_warning_for_origin_chat():
    tool, store, _ = _tool(context=_private("123"))

    await tool.execute(operation="set", path="llm.model", value="x")

    (warning,) = store.take_warnings()
    assert (warning.agent_id, warning.channel, warning.chat_id) == (AGENT, "telegram", "123")


async def test_channel_without_outbound_gets_no_warning_or_promise():
    rest = ChannelContext(channel_type="rest", user_id="local")
    tool, store, _ = _tool(context=rest, has_outbound=lambda channel: channel == "telegram")

    r = await tool.execute(operation="set", path="llm.model", value="x")

    assert r.success is True
    assert "confirmation here" not in r.output
    assert store.take_warnings() == []


async def test_in_group_warning_goes_to_group_chat():
    group = ChannelContext(channel_type="telegram", user_id="anacleto", chat_id="-1001")
    tool, store, _ = _tool(context=group)

    await tool.execute(operation="set", path="llm.model", value="x")

    (warning,) = store.take_warnings()
    assert warning.chat_id == "-1001"


async def test_noop_says_so_and_does_not_request_reload():
    tool, store, reloader = _tool()

    r = await tool.execute(operation="set", path="llm.model", value="a")

    assert r.success is True
    assert r.output == "llm.model is already 'a'. Nothing to change."
    assert reloader.requested == 0 and store.paths_runtime(AGENT) == frozenset()


async def test_fixed_path_says_it_cannot_and_points_to_editing_files():
    tool, _, reloader = _tool()

    r = await tool.execute(operation="set", path="embedding.model_dirname", value="x")

    assert r.success is False and r.retryable is False
    assert "'embedding.model_dirname' cannot be changed at runtime" in r.output
    assert "Edit the config files and restart" in r.output
    assert reloader.requested == 0


async def test_unknown_path_suggests_neighbors():
    tool, _, _ = _tool()

    r = await tool.execute(operation="set", path="llm.modelo", value="x")

    assert r.success is False and r.retryable is False
    assert r.output == (
        "No configuration parameter at 'llm.modelo'. "
        "Did you mean one of: llm.model, llm.temperature?"
    )


async def test_unknown_path_without_neighbors_points_to_config_tool():
    tool, _, _ = _tool()

    r = await tool.execute(operation="set", path="zzz", value="x")

    assert "'config' tool" in r.output


async def test_loader_rejects_and_error_is_named():
    def validate(candidate):
        if candidate.paths_runtime(AGENT):
            raise ConfigError("llm.temperature: debe ser <= 2")
        return deep_merge(BASE, {})

    tool, store, reloader = _tool(validate=validate)

    r = await tool.execute(operation="set", path="llm.temperature", value=9)

    assert r.success is False and r.retryable is False
    assert r.output.startswith("Rejected, nothing was changed: the configuration would not load")
    assert "debe ser <= 2" in r.output
    assert reloader.requested == 0 and store.paths_runtime(AGENT) == frozenset()


async def test_adapter_verification_rejects_with_its_message():
    def validate(candidate):
        if candidate.paths_runtime(AGENT):
            raise ConstructionRejectedError("Proveedor LLM 'foo' no encontrado. Disponibles: []")
        return deep_merge(BASE, {})

    tool, _, _ = _tool(validate=validate)

    r = await tool.execute(operation="set", path="llm.model", value="x")

    assert r.output == (
        "Rejected, nothing was changed: Proveedor LLM 'foo' no encontrado. Disponibles: []"
    )


async def test_broken_disk_is_distinguished_from_requested_change():
    def validate(candidate):
        raise ConfigError("agents/anacleto.yaml: YAML inválido")

    tool, _, _ = _tool(validate=validate)

    r = await tool.execute(operation="set", path="llm.model", value="x")

    assert "config files on disk do not load right now" in r.output
    assert "were they edited without a reload?" in r.output
    assert "YAML inválido" in r.output


async def test_pending_manual_reload_asks_to_retry_after_restart():
    tool, store, reloader = _tool(mode="descartar")

    r = await tool.execute(operation="set", path="llm.model", value="x")

    assert r.success is False and r.retryable is False
    assert r.output == (
        "A manual reload is in progress and runtime changes are being discarded. "
        "Try again after the restart."
    )
    assert reloader.requested == 0 and store.paths_runtime(AGENT) == frozenset()


@pytest.mark.parametrize("path", ["", "   ", None])
async def test_empty_or_blank_path_is_missing_path(path):
    tool, _, _ = _tool()

    r = await tool.execute(operation="set", path=path, value=1)

    assert r.output == "'path' is required."
