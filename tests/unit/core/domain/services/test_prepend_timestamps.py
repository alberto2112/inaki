"""Tests unitarios para ``prepend_timestamps``."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from inaki.kernel.domain.prepend_timestamps import prepend_timestamps
from inaki.shared.message import Message, Role


def _msg(
    role: Role,
    content: str,
    ts: datetime | None = None,
    tool_calls: list[dict] | None = None,
    tool_call_id: str | None = None,
) -> Message:
    return Message(
        role=role,
        content=content,
        timestamp=ts,
        tool_calls=tool_calls,
        tool_call_id=tool_call_id,
    )


def test_prepend_user_with_timestamp():
    ts = datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc)
    out = prepend_timestamps([_msg(Role.USER, "hola", ts=ts)])
    assert len(out) == 1
    assert out[0].content.endswith("hola")
    assert out[0].content.startswith("[")
    assert "] hola" in out[0].content


def test_assistant_stays_intact_even_if_has_timestamp():
    """Si el modelo ve sus respuestas con ``[ts]``, las imita y contesta con fecha."""
    ts = datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc)
    out = prepend_timestamps([_msg(Role.ASSISTANT, "buenas", ts=ts)])
    assert out[0].content == "buenas"


def test_does_not_mutate_original_message():
    """``model_copy`` evita mutar la entidad original — invariante de pureza."""
    ts = datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc)
    original = _msg(Role.USER, "hola", ts=ts)
    out = prepend_timestamps([original])
    assert original.content == "hola"
    assert out[0].content != "hola"


def test_intact_if_timestamp_is_none():
    """Working messages del tool loop sin timestamp quedan intactos."""
    msg = _msg(Role.USER, "hola", ts=None)
    out = prepend_timestamps([msg])
    assert out[0].content == "hola"


def test_intact_if_content_empty():
    """Assistant con tool_calls y content vacío NO se prefija — el builder
    convierte content vacío a None y meterle ``[ts] `` rompería el contrato."""
    ts = datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc)
    msg = _msg(Role.ASSISTANT, "", ts=ts, tool_calls=[{"id": "x"}])
    out = prepend_timestamps([msg])
    assert out[0].content == ""


def test_tool_role_untouched():
    """Los TOOL responses no llevan timestamp — sería ruido para el LLM."""
    ts = datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc)
    msg = _msg(Role.TOOL, "resultado", ts=ts, tool_call_id="abc")
    out = prepend_timestamps([msg])
    assert out[0].content == "resultado"


def test_tool_result_role_untouched():
    ts = datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc)
    msg = _msg(Role.TOOL_RESULT, "x", ts=ts)
    out = prepend_timestamps([msg])
    assert out[0].content == "x"


def test_system_role_untouched():
    ts = datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc)
    msg = _msg(Role.SYSTEM, "soy system", ts=ts)
    out = prepend_timestamps([msg])
    assert out[0].content == "soy system"


def test_list_empty_returns_list_empty():
    assert prepend_timestamps([]) == []


def test_mix_roles_and_states():
    """Una conversación realista: history con timestamps + working msg sin ts."""
    ts1 = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    ts2 = datetime(2026, 5, 1, 12, 0, 5, tzinfo=timezone.utc)
    msgs = [
        _msg(Role.USER, "hola", ts=ts1),
        _msg(Role.ASSISTANT, "buenas", ts=ts2),
        _msg(Role.USER, "ahora", ts=None),  # working, sin timestamp
    ]
    out = prepend_timestamps(msgs)
    assert "] hola" in out[0].content
    assert out[1].content == "buenas"
    assert out[2].content == "ahora"


def test_format_includes_date_and_time_local():
    ts = datetime(2026, 5, 1, 12, 30, 45, tzinfo=timezone.utc)
    out = prepend_timestamps([_msg(Role.USER, "x", ts=ts)])
    # No asumimos la TZ local del runner — solo el shape.
    assert re.match(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}.*\] x$", out[0].content)


def test_block_group_carries_timestamp_message():
    """El prefijo va ANTES de coalescer: cada mensaje del bloque conserva su hora."""
    from inaki.kernel._turn_pipeline import assemble_turn_messages

    ts1 = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    ts2 = datetime(2026, 5, 1, 12, 0, 7, tzinfo=timezone.utc)
    history = [
        _msg(Role.USER, "@juan (Juan) said: hola", ts=ts1),
        _msg(Role.USER, "@marta (Marta) said: buenas", ts=ts2),
    ]
    user_msg, messages = assemble_turn_messages(
        history=history,
        user_input=None,
        channel="telegram",
        timestamp_channels=frozenset({"telegram"}),
    )

    assert user_msg is None
    assert len(messages) == 1
    lines = messages[0].content.split("\n")
    assert len(lines) == 2
    assert re.match(r"^\[.+\] @juan \(Juan\) said: hola$", lines[0])
    assert re.match(r"^\[.+\] @marta \(Marta\) said: buenas$", lines[1])
