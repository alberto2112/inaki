"""Los helpers compartidos de la tool ``scheduler``: el punto ÚNICO de paridad.

Antes ``_create`` y ``_update`` tenían cada uno su copia del parseo del schedule
y de la resolución del payload (nota ``scheduler-trigger-type-mutable``: la
paridad dependía de acordarse). Ahora hay una sola función por regla; estos
tests fijan esas reglas donde viven, y la tabla de despacho garantiza que la
fachada no conoce operaciones que no existan.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from inaki.kernel.ports.tool_port import ToolResult
from inaki.scheduler.domain.task import (
    AgentSendPayload,
    ChannelSendPayload,
    ScheduledTask,
    TaskKind,
    TriggerType,
)
from inaki.scheduler.tools._context import Context
from inaki.scheduler.tools._params import resolve_schedule_param, resolver_trigger_payload
from inaki.scheduler.tools.operations import OPERATIONS
from inaki.scheduler.tools.scheduler_tool import SchedulerTool
from inaki.shared.channel_context import ChannelContext


def _ctx(context: ChannelContext | None) -> Context:
    return Context(
        uc=MagicMock(),
        runner=MagicMock(),
        agent_id="agente",
        user_timezone="UTC",
        get_channel_context=lambda: context,
    )


def _task_channel_send(target: str) -> ScheduledTask:
    return ScheduledTask(
        name="t",
        task_kind=TaskKind.ONESHOT,
        trigger_type=TriggerType.CHANNEL_SEND,
        trigger_payload=ChannelSendPayload(text="hola", target=target),
        schedule=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        created_by="agente",
    )


# --- schedule contra el kind EFECTIVO --------------------------------------


def test_recurring_passes_cron_raw_and_rejects_offset() -> None:
    assert (
        resolve_schedule_param("0 8 * * *", is_recurring=True, user_timezone="UTC") == "0 8 * * *"
    )
    err = resolve_schedule_param("+2h", is_recurring=True, user_timezone="UTC")
    assert isinstance(err, ToolResult) and "cron expression" in err.output


def test_oneshot_normalizes_relative_iso_and_rejects_past() -> None:
    relative = resolve_schedule_param("+2h", is_recurring=False, user_timezone="UTC")
    assert isinstance(relative, str) and datetime.fromisoformat(relative) > datetime.now(
        timezone.utc
    )
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert resolve_schedule_param(future, is_recurring=False, user_timezone="UTC") == future
    past_time = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    err = resolve_schedule_param(past_time, is_recurring=False, user_timezone="UTC")
    assert isinstance(err, ToolResult) and "in the past" in err.output


# --- destino de channel_send y alias de agent_send, iguales en create y update ---


def test_channel_send_without_target_falls_conversation_create() -> None:
    ctx = _ctx(ChannelContext(channel_type="telegram", user_id="42"))
    payload = resolver_trigger_payload(ctx, "channel_send", {"text": "hola"}, existing=None)
    assert isinstance(payload, ChannelSendPayload) and payload.target == "telegram:42"


def test_channel_send_without_target_keeps_target_task_update() -> None:
    ctx = _ctx(ChannelContext(channel_type="telegram", user_id="42"))
    payload = resolver_trigger_payload(
        ctx,
        "channel_send",
        {"text": "hola"},
        existing=_task_channel_send("telegram:-100"),
    )
    assert isinstance(payload, ChannelSendPayload) and payload.target == "telegram:-100"


def test_channel_send_without_target_nor_conversation_is_error_actionable() -> None:
    err = resolver_trigger_payload(_ctx(None), "channel_send", {"text": "hola"}, existing=None)
    assert isinstance(err, ToolResult) and "'target' explícito" in err.output


def _task_agent_send(output_channel: str | None) -> ScheduledTask:
    return ScheduledTask(
        name="t",
        task_kind=TaskKind.ONESHOT,
        trigger_type=TriggerType.AGENT_SEND,
        trigger_payload=AgentSendPayload(agent_id="otro", task="x", output_channel=output_channel),
        schedule=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        created_by="agente",
    )


def test_agent_send_resolves_self_and_inherits_channel_active_create_and_update() -> None:
    """La misma regla que el ``target`` de ``channel_send``: sin dato, la conversación."""
    ctx = _ctx(ChannelContext(channel_type="telegram", user_id="42"))
    en_create = resolver_trigger_payload(
        ctx, "agent_send", {"task": "x", "agent_id": "self"}, existing=None
    )
    en_update = resolver_trigger_payload(
        ctx, "agent_send", {"task": "x"}, existing=_task_agent_send(None)
    )
    assert isinstance(en_create, AgentSendPayload) and isinstance(en_update, AgentSendPayload)
    assert en_create.agent_id == "agente" and en_update.agent_id == "agente"
    assert en_create.output_channel == "telegram:42"
    assert en_update.output_channel == "telegram:42"


def test_agent_send_update_keeps_output_channel_task() -> None:
    ctx = _ctx(ChannelContext(channel_type="telegram", user_id="42"))
    payload = resolver_trigger_payload(
        ctx, "agent_send", {"task": "y"}, existing=_task_agent_send("telegram:-100")
    )
    assert isinstance(payload, AgentSendPayload) and payload.output_channel == "telegram:-100"


# --- la tabla de despacho ES el contrato ------------------------------------


def test_schema_exposes_exactly_operations_table() -> None:
    enum = SchedulerTool.parameters_schema["properties"]["operation"]["enum"]
    assert enum == list(OPERATIONS)
    assert set(OPERATIONS) == {
        "create",
        "list",
        "get",
        "update",
        "delete",
        "enable",
        "disable",
        "run",
        "logs",
        "log_get",
    }


# --- output_channel explícito de agent_send ---------------------------------


def test_agent_send_output_channel_explicit_overrides_task_update() -> None:
    ctx = _ctx(ChannelContext(channel_type="telegram", user_id="42"))
    payload = resolver_trigger_payload(
        ctx,
        "agent_send",
        {"task": "y", "output_channel": " telegram:-555 "},
        existing=_task_agent_send("telegram:-100"),
    )
    assert isinstance(payload, AgentSendPayload) and payload.output_channel == "telegram:-555"


def test_agent_send_output_channel_badly_formed_is_error_actionable() -> None:
    err = resolver_trigger_payload(
        _ctx(None), "agent_send", {"task": "y", "output_channel": "telegram"}, existing=None
    )
    assert isinstance(err, ToolResult) and "Invalid 'output_channel'" in err.output


def test_schema_documents_output_channel_agent_send() -> None:
    desc = SchedulerTool.parameters_schema["properties"]["trigger_payload"]["description"]
    assert "output_channel" in desc
