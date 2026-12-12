"""Funciones puras del kernel sobre un historial en memoria.

``normalize_protocol_groups`` vivía en el adapter SQLite
(``_drop_orphan_tool_messages``); se movió al kernel para que un historial que
NO viene de ``history.db`` (el que manda la app en un turno efímero) pase por
la misma normalización. ``window_per_conversation`` es el equivalente en
memoria del corte SQL de ``SQLiteHistoryStore.load``.
"""

from __future__ import annotations

from inaki.kernel.domain.protocol_history import (
    normalize_protocol_groups,
    window_per_conversation,
)
from inaki.shared.message import Message, Role

_TC = [{"id": "call_1", "type": "function", "function": {"name": "a", "arguments": "{}"}}]


def _tool(txt, tc_id="call_1"):
    return Message(role=Role.TOOL, content=txt, tool_call_id=tc_id)


def _a_tc(txt, tool_calls=None):
    return Message(role=Role.ASSISTANT, content=txt, tool_calls=tool_calls or _TC)


def _user(txt):
    return Message(role=Role.USER, content=txt)


def _a(txt):
    return Message(role=Role.ASSISTANT, content=txt)


# ---------------------------------------------------------------------------
# normalizar_grupos_protocolares (antes _drop_orphan_tool_messages del adapter)
# ---------------------------------------------------------------------------


def test_orphans_at_start_and_middle_are_dropped():
    seq = [
        _tool("huérfano-inicio"),
        _user("u1"),
        _a_tc("abre grupo"),
        _tool("r1"),
        _a("final"),
        _tool("huérfano-medio"),
    ]
    out = normalize_protocol_groups(seq)
    assert [m.content for m in out] == ["u1", "abre grupo", "r1", "final"]


def test_incomplete_group_is_discarded_whole():
    dos_calls = [
        {"id": "call_1", "type": "function", "function": {"name": "a", "arguments": "{}"}},
        {"id": "call_2", "type": "function", "function": {"name": "b", "arguments": "{}"}},
    ]
    seq = [
        _user("u1"),
        _a_tc("grupo trunco", tool_calls=dos_calls),
        _tool("solo el primero", tc_id="call_1"),
        _user("u2"),
    ]
    out = normalize_protocol_groups(seq)
    assert [m.content for m in out] == ["u1", "u2"]


def test_interleaved_user_is_relocated_after_group():
    seq = [_a_tc("abre grupo"), _user("para"), _tool("r1"), _a("final")]
    out = normalize_protocol_groups(seq)
    assert [m.content for m in out] == ["abre grupo", "r1", "para", "final"]


def test_interleaved_assistant_is_relocated_after_group():
    """Regresión de `outbound-send-single-owner`: el envío persistido desde
    DENTRO de la tool no puede romper el grupo."""
    seq = [
        _user("mandame el fichero"),
        _a_tc(""),
        _a("caption del envío"),
        _tool('{"sent": true}'),
        _a("ahí lo tenés"),
    ]
    out = normalize_protocol_groups(seq)
    assert [m.content for m in out] == [
        "mandame el fichero",
        "",
        '{"sent": true}',
        "caption del envío",
        "ahí lo tenés",
    ]
    assert out[1].tool_calls == _TC
    assert out[2].tool_call_id == "call_1"


def test_assistant_with_tool_calls_still_cuts_the_group():
    other = [{"id": "call_2", "type": "function", "function": {"name": "b", "arguments": "{}"}}]
    seq = [_a_tc("grupo trunco"), _a_tc("grupo nuevo", tool_calls=other), _tool("r2", "call_2")]
    out = normalize_protocol_groups(seq)
    assert [m.content for m in out] == ["grupo nuevo", "r2"]


def test_does_not_mutate_input_list():
    seq = [_tool("huérfano"), _user("u1")]
    normalize_protocol_groups(seq)
    assert [m.content for m in seq] == ["huérfano", "u1"]


# ---------------------------------------------------------------------------
# ventana_por_conversacion — mismo corte que el SQL de SQLiteHistoryStore.load
# ---------------------------------------------------------------------------


def test_window_counts_conversation_not_rows():
    """El rastro de tools no consume la ventana (invariante
    `ventana-cuenta-conversacion`): con max_n=2 entran los dos últimos
    mensajes conversacionales y TODO lo que hay desde el primero de ellos."""
    seq = [
        _user("u1"),
        _a("a1"),
        _user("u2"),
        _a_tc("llama"),
        _tool("r1"),
        _a("a2"),
    ]
    out = window_per_conversation(seq, 2)
    assert [m.content for m in out] == ["u2", "llama", "r1", "a2"]


def test_window_with_less_conversation_than_limit_does_not_cut():
    seq = [_user("u1"), _a_tc("llama"), _tool("r1"), _a("a1")]
    assert window_per_conversation(seq, 10) == seq


def test_zero_window_is_unlimited():
    seq = [_user("u1"), _a("a1"), _user("u2")]
    assert window_per_conversation(seq, 0) == seq


def test_window_cutting_inside_a_group_is_normalized_afterwards():
    """El corte puede dejar un tool result huérfano al principio (su
    assistant quedó afuera): la ventana no lo arregla, lo arregla la
    normalización, igual que en el load SQL."""
    seq = [
        _a_tc("llama"),
        _user("u-intercalado"),
        _tool("r1"),
        _a("a1"),
    ]
    cut = window_per_conversation(seq, 2)
    assert [m.content for m in cut] == ["u-intercalado", "r1", "a1"]
    assert [m.content for m in normalize_protocol_groups(cut)] == [
        "u-intercalado",
        "a1",
    ]
