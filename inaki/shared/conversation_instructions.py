"""Instrucciones propias de una conversación: su tope y su forma guardada.

Las escribe una persona (app o CLI) y entran en cada system prompt de esa conversación.
No son la memoria caliente (``hot.md``): esa es del agente y va por persona o grupo.
"""

from __future__ import annotations

MAX_INSTRUCTIONS_CHARS = 4000
"""Tope de caracteres: el texto viaja en TODOS los turnos de la conversación."""


def clean_instructions(text: str) -> str:
    """El texto tal como se guarda. Lanza ``ValueError`` si supera el tope."""
    clean = text.strip()
    if len(clean) > MAX_INSTRUCTIONS_CHARS:
        raise ValueError(
            f"Las instrucciones tienen {len(clean)} caracteres; "
            f"el máximo es {MAX_INSTRUCTIONS_CHARS}."
        )
    return clean
