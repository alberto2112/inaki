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

TITULO_MAXIMO = 60
"""Caracteres máximos del título que se guarda."""
ESPERA_TITULO_SEGUNDOS = 20.0
"""Tope de la llamada al LLM: un título no vale un turno colgado."""
_MAX_ENTRADA = 500
"""Caracteres de cada mitad de la conversación que se le mandan al modelo."""

# Es un prompt que lee el modelo: va en inglés (convención del proyecto).
_PROMPT = (
    "You write short titles for chat conversations. Given the first message of the user "
    "and the assistant's reply, answer with ONLY a title of at most 6 words, written in the "
    "same language as the user's message. No quotes, no trailing punctuation, no "
    "explanations, no markdown."
)

_COMILLAS = "\"'`“”„«»‘’‹›"
_ESPACIOS = re.compile(r"\s+")


def sanear_titulo(crudo: str) -> str | None:
    """El título limpio: primera línea útil, sin comillas, espacios normalizados y acotado."""
    for linea in crudo.splitlines():
        limpia = _ESPACIOS.sub(" ", linea).strip().strip(_COMILLAS).strip()
        if limpia:
            return limpia[:TITULO_MAXIMO].rstrip() or None
    return None


async def generar_titulo(llm: ILLMProvider | None, mensaje: str, respuesta: str) -> str | None:
    """El título de una conversación a partir de su primer mensaje y la respuesta.

    ``None`` si no hay LLM, si falla, si tarda demasiado o si no devuelve nada utilizable.
    """
    if llm is None:
        return None
    pregunta = (
        f"User message:\n{mensaje[:_MAX_ENTRADA]}\n\nAssistant reply:\n{respuesta[:_MAX_ENTRADA]}"
    )
    try:
        resultado = await asyncio.wait_for(
            llm.complete([Message(role=Role.USER, content=pregunta)], _PROMPT),
            ESPERA_TITULO_SEGUNDOS,
        )
    except Exception as exc:  # noqa: BLE001 — sin título no pasa nada; solo se loguea la clase
        logger.info("Android: no se pudo generar el título (%s)", type(exc).__name__)
        return None
    return sanear_titulo(resultado.text)
