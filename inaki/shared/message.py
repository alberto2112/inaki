from datetime import datetime
from enum import Enum

from pydantic import BaseModel


class Role(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"
    TOOL_RESULT = "tool_result"


class MessageOrigin(str, Enum):
    """Who produced a ``user`` message that the person did not type.

    ``None`` on ``Message.origin`` means the person wrote it. The kernel only records
    the origin; each channel decides what to show (a client that lists the history
    hides these rows, the LLM still sees them as context).
    """

    SCHEDULER = "scheduler"  # prompt of an ``agent_send`` scheduled task
    BACKGROUND = "background"  # ``[bg-N]`` result of a background delegation


class MessageDelivery(str, Enum):
    """Where a stored ``user`` message is while the agent has not read it yet.

    ``None`` on ``Message.delivery`` means the agent read it (or nobody tracks it).
    """

    QUEUED = "encolado"  # waits for the live turn to drain it; it can be withdrawn
    DEPOSITED = "depositado"  # stored without a turn; the next turn reads it


class Message(BaseModel):
    role: Role
    content: str
    timestamp: datetime | None = None
    # Campos para el protocolo de tool calls (solo en working_messages del tool loop,
    # nunca se persisten en historial).
    tool_calls: list[dict] | None = None  # assistant message con tool calls
    tool_call_id: str | None = None  # tool result vinculado a un tool call
    # Cadena de razonamiento del LLM (DeepSeek thinking mode, o-series, etc.).
    # Mismo patrón que tool_calls: vive en working_messages, se re-inyecta como
    # ``reasoning_content`` en el payload al provider, y se descarta al final
    # del tool loop. NUNCA se persiste.
    thinking: str | None = None
    # Contenido crudo del assistant tal como lo devolvió el provider, OPACO para
    # el kernel. Existe para providers que exigen recibir de vuelta, sin tocar,
    # bloques que el dominio no modela (Anthropic: ``thinking`` con su
    # ``signature``, obligatorio en el tool loop). Mismo ciclo de vida que
    # ``thinking``: vive en working_messages del turno en vuelo y NUNCA se
    # persiste. Los providers que no lo entienden lo ignoran.
    provider_content: dict | None = None
    # Scope del mensaje cuando viene del historial. None en working_messages del
    # tool loop o en mensajes que aún no se persistieron. Permite agrupar por
    # conversación al consolidar memoria sin necesidad de un nuevo entity.
    channel: str | None = None
    chat_id: str | None = None
    # Quién generó el mensaje cuando no lo escribió la persona (ver ``MessageOrigin``).
    # Se persiste en ``history.db``; ``None`` = lo escribió el usuario.
    origin: MessageOrigin | None = None
    # Id que el CLIENTE le puso al mensaje antes de enviarlo (no es el id de la fila). Se
    # persiste con él para reconocer un reenvío; ``None`` si el canal no manda ninguno.
    client_message_id: str | None = None
    # Si la tool terminó bien (``ToolResult.success``), en su mensaje ``tool``. Se persiste
    # para que un cliente lo muestre; el LLM no lo ve. ``None`` = no se sabe (filas viejas).
    tool_ok: bool | None = None
    # Dónde está el mensaje mientras el agente no lo leyó (ver ``MessageDelivery``). Se
    # persiste en ``history.db``; ``None`` = ya lo leyó. En lo que devuelven el drenaje y
    # ``take_waiting`` es el estado que TENÍA: dice cuáles se acaban de leer.
    delivery: MessageDelivery | None = None
    # Id de la fila, solo en lo que devuelven el drenaje y ``take_waiting``.
    row_id: int | None = None
