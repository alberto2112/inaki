"""Título automático de una conversación: una llamada corta al ``llm`` del agente.

Lo usan los dos caminos (la sesión persistente y el primer turno efímero) y no hay un
segundo camino de construcción: el puerto ``ILLMProvider`` del agente se inyecta. Sin
herramientas, un solo ``complete``. Un fallo nunca rompe el turno: no hay título y se
loguea SOLO la clase de la excepción (el texto puede traer contenido de la conversación).
"""

from __future__ import annotations

import asyncio
import logging
import re

from inaki.kernel.ports.llm_port import ILLMProvider
from inaki.shared.message import Message, Role

logger = logging.getLogger(__name__)

TITLE_MAX = 60
"""Caracteres máximos del título que se guarda."""
TITLE_WAIT_SECONDS = 20.0
"""Tope de la llamada al LLM: un título no vale un turno colgado."""
_MAX_INPUT = 500
"""Caracteres de cada mitad de la conversación que se le mandan al modelo."""

# Es un prompt que lee el modelo: va en inglés (convención del proyecto).
_PROMPT = (
    "You write short titles for chat conversations. Given the first message of the user "
    "and the assistant's reply, answer with ONLY a title of at most 6 words, written in the "
    "same language as the user's message. No quotes, no trailing punctuation, no "
    "explanations, no markdown."
)

_QUOTES = "\"'`“”„«»‘’‹›"
_WHITESPACE = re.compile(r"\s+")


def sanitize_title(raw: str) -> str | None:
    """El título limpio: primera línea útil, sin comillas, espacios normalizados y acotado."""
    for line in raw.splitlines():
        cleaned = _WHITESPACE.sub(" ", line).strip().strip(_QUOTES).strip()
        if cleaned:
            return cleaned[:TITLE_MAX].rstrip() or None
    return None


async def generate_title(llm: ILLMProvider | None, message: str, response: str) -> str | None:
    """El título de una conversación a partir de su primer mensaje y la respuesta.

    ``None`` si no hay LLM, si falla, si tarda demasiado o si no devuelve nada utilizable.
    """
    if llm is None:
        return None
    question = f"User message:\n{message[:_MAX_INPUT]}\n\nAssistant reply:\n{response[:_MAX_INPUT]}"
    try:
        result = await asyncio.wait_for(
            llm.complete([Message(role=Role.USER, content=question)], _PROMPT),
            TITLE_WAIT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 — sin título no pasa nada; solo se loguea la clase
        logger.info("Gateway: no se pudo generar el título (%s)", type(exc).__name__)
        return None
    return sanitize_title(result.text)
