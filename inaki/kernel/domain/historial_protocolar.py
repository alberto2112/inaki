"""
Funciones puras sobre un historial en memoria: normalización de grupos
protocolares y ventana por conversación.

Viven en el kernel para que CUALQUIER historial pase por las mismas reglas:
el que carga ``SQLiteHistoryStore`` y el que manda un cliente en un turno
efímero, que nunca toca ``history.db``.
"""

from __future__ import annotations

from collections.abc import Sequence

from inaki.shared.message import Message, Role


def es_conversacional(m: Message) -> bool:
    """User o assistant de texto: lo que cuenta para la ventana y para ``trim``.

    El rastro protocolar (``tool`` results y el assistant con ``tool_calls``) no
    cuenta (invariante ``ventana-cuenta-conversacion``).
    """
    return m.role in (Role.USER, Role.ASSISTANT) and not m.tool_calls


def ventana_por_conversacion(messages: Sequence[Message], max_n: int) -> list[Message]:
    """Recorta a los ``max_n`` mensajes conversacionales más recientes.

    Equivalente en memoria del corte SQL de ``SQLiteHistoryStore.load``: el
    corte es el ``max_n``-ésimo conversacional más reciente y se conserva TODO
    desde ahí, rastro incluido. Con menos conversación que la ventana, o con
    ``max_n <= 0``, no corta. No normaliza: si el corte cae dentro de un grupo,
    lo arregla ``normalizar_grupos_protocolares``, igual que en el load SQL.
    """
    if max_n <= 0:
        return list(messages)
    vistos = 0
    for i in range(len(messages) - 1, -1, -1):
        if es_conversacional(messages[i]):
            vistos += 1
            if vistos == max_n:
                return list(messages[i:])
    return list(messages)


def normalizar_grupos_protocolares(messages: Sequence[Message]) -> list[Message]:
    """Normaliza los grupos protocolares assistant+tool_calls ↔ tool results
    de la ventana cargada para que el provider nunca reciba un grupo roto (400).

    Tres garantías (OpenAI y Anthropic exigen que cada ``tool_call_id`` del
    assistant tenga su tool result emparejado, contiguo y completo):

    1. **Tool huérfano** (su assistant quedó fuera de la ventana ``max_messages``
       o lo borró un ``trim``) → se descarta.
    2. **Grupo incompleto** (assistant con tool_calls cuyos results FALTAN —
       típico: crash del daemon a mitad de un batch con persistencia
       incremental) → se descarta el assistant Y sus results parciales.
    3. **Mensajes intercalados dentro de un grupo** → se REUBICAN inmediatamente
       después del grupo completo. Dos escritores concurrentes los producen:
       ``role=user`` (in-flight injection: el inbound adapter persistió un
       mensaje del usuario mientras las tools del batch corrían) y ``role=
       assistant`` SIN tool_calls (un adapter outbound que persiste su propio
       envío desde DENTRO de la tool, ej. ``TelegramChannelOutbound``).
       Reubicarlos coincide con lo que el LLM vio en vivo (el drain los presenta
       tras el batch) y respeta la contigüidad que exigen los providers.

       Sin esto, el intercalado rompía el grupo y se perdía el rastro ENTERO de
       la tool call (assistant + results), dejando al agente amnésico de su
       propia acción — reenviaba ficheros ya enviados y negaba haberlos enviado
       (ver nota de migración ``outbound-send-single-owner`` en CLAUDE.md).

    Un assistant CON tool_calls sí corta el escaneo: abre un grupo nuevo, no es
    un intercalado.

    Escaneo lineal por grupos. Sin mensajes ``role=tool`` ni assistants con
    tool_calls, devuelve la lista tal cual (flag persist-tool-calls apagado).
    """
    result: list[Message] = []
    i = 0
    n = len(messages)
    while i < n:
        m = messages[i]
        if m.role == Role.ASSISTANT and m.tool_calls:
            expected = {tc.get("id", "") for tc in m.tool_calls}
            group_tools: list[Message] = []
            deferred: list[Message] = []  # mensajes intercalados dentro del grupo
            j = i + 1
            while j < n and expected:
                nxt = messages[j]
                if nxt.role == Role.TOOL and nxt.tool_call_id in expected:
                    group_tools.append(nxt)
                    expected.discard(nxt.tool_call_id)
                    j += 1
                    continue
                if nxt.role == Role.USER or (nxt.role == Role.ASSISTANT and not nxt.tool_calls):
                    deferred.append(nxt)
                    j += 1
                    continue
                break  # assistant CON tool_calls o un tool ajeno → el grupo quedó trunco
            if expected:
                # Grupo incompleto: drop assistant + results parciales; los
                # intercalados se conservan (contenido real que el usuario vio,
                # ajeno al grupo roto).
                result.extend(deferred)
            else:
                result.append(m)
                result.extend(group_tools)
                result.extend(deferred)
            i = j
            continue
        if m.role == Role.TOOL:
            # Huérfano top-level (su assistant quedó fuera de la ventana).
            i += 1
            continue
        result.append(m)
        i += 1
    return result
