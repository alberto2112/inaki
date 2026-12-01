"""Funciones puras del kernel sobre un historial en memoria.

``normalizar_grupos_protocolares`` vivía en el adapter SQLite
(``_drop_orphan_tool_messages``); se movió al kernel para que un historial que
NO viene de ``history.db`` (el que manda la app en un turno efímero) pase por
la misma normalización. ``ventana_por_conversacion`` es el equivalente en
memoria del corte SQL de ``SQLiteHistoryStore.load``.
"""

from __future__ import annotations

from inaki.kernel.domain.historial_protocolar import (
    normalizar_grupos_protocolares,
    ventana_por_conversacion,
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


def test_huerfanos_al_inicio_y_en_el_medio_se_caen():
    seq = [
        _tool("huérfano-inicio"),
        _user("u1"),
        _a_tc("abre grupo"),
        _tool("r1"),
        _a("final"),
        _tool("huérfano-medio"),
    ]
    out = normalizar_grupos_protocolares(seq)
    assert [m.content for m in out] == ["u1", "abre grupo", "r1", "final"]


def test_grupo_incompleto_se_descarta_entero():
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
    out = normalizar_grupos_protocolares(seq)
    assert [m.content for m in out] == ["u1", "u2"]


def test_user_intercalado_se_reubica_tras_el_grupo():
    seq = [_a_tc("abre grupo"), _user("para"), _tool("r1"), _a("final")]
    out = normalizar_grupos_protocolares(seq)
    assert [m.content for m in out] == ["abre grupo", "r1", "para", "final"]


def test_assistant_intercalado_se_reubica_tras_el_grupo():
    """Regresión de `outbound-send-single-owner`: el envío persistido desde
    DENTRO de la tool no puede romper el grupo."""
    seq = [
        _user("mandame el fichero"),
        _a_tc(""),
        _a("caption del envío"),
        _tool('{"sent": true}'),
        _a("ahí lo tenés"),
    ]
    out = normalizar_grupos_protocolares(seq)
    assert [m.content for m in out] == [
        "mandame el fichero",
        "",
        '{"sent": true}',
        "caption del envío",
        "ahí lo tenés",
    ]
    assert out[1].tool_calls == _TC
    assert out[2].tool_call_id == "call_1"


def test_assistant_con_tool_calls_sigue_cortando_el_grupo():
    otro = [{"id": "call_2", "type": "function", "function": {"name": "b", "arguments": "{}"}}]
    seq = [_a_tc("grupo trunco"), _a_tc("grupo nuevo", tool_calls=otro), _tool("r2", "call_2")]
    out = normalizar_grupos_protocolares(seq)
    assert [m.content for m in out] == ["grupo nuevo", "r2"]


def test_no_muta_la_lista_de_entrada():
    seq = [_tool("huérfano"), _user("u1")]
    normalizar_grupos_protocolares(seq)
    assert [m.content for m in seq] == ["huérfano", "u1"]


# ---------------------------------------------------------------------------
# ventana_por_conversacion — mismo corte que el SQL de SQLiteHistoryStore.load
# ---------------------------------------------------------------------------


def test_ventana_cuenta_conversacion_no_filas():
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
    out = ventana_por_conversacion(seq, 2)
    assert [m.content for m in out] == ["u2", "llama", "r1", "a2"]


def test_ventana_con_menos_conversacion_que_el_limite_no_corta():
    seq = [_user("u1"), _a_tc("llama"), _tool("r1"), _a("a1")]
    assert ventana_por_conversacion(seq, 10) == seq


def test_ventana_cero_es_sin_limite():
    seq = [_user("u1"), _a("a1"), _user("u2")]
    assert ventana_por_conversacion(seq, 0) == seq


def test_ventana_que_corta_dentro_de_un_grupo_se_normaliza_despues():
    """El corte puede dejar un tool result huérfano al principio (su
    assistant quedó afuera): la ventana no lo arregla, lo arregla la
    normalización, igual que en el load SQL."""
    seq = [
        _a_tc("llama"),
        _user("u-intercalado"),
        _tool("r1"),
        _a("a1"),
    ]
    cortada = ventana_por_conversacion(seq, 2)
    assert [m.content for m in cortada] == ["u-intercalado", "r1", "a1"]
    assert [m.content for m in normalizar_grupos_protocolares(cortada)] == [
        "u-intercalado",
        "a1",
    ]
