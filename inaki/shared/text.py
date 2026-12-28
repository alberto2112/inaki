"""Búsqueda de texto literal sin distinguir mayúsculas ni acentos."""

from __future__ import annotations

import unicodedata

_EXCERPT_CONTEXT = 60
"""Caracteres que rodean a la coincidencia en el fragmento."""


def fold(text: str) -> str:
    """``texto`` sin mayúsculas ni acentos."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def excerpt_of(text: str, needle: str) -> str | None:
    """La coincidencia de ``needle`` (ya plegado) con su contexto, en una línea, o ``None``."""
    start = fold(text).find(needle)
    if start < 0:
        return None
    # Plegar puede cambiar el largo ("ß" → "ss"): se vuelve a la posición del original.
    positions = [i for i, char in enumerate(text) for _ in fold(char)]
    first, last = positions[start], positions[start + len(needle) - 1]
    begin, end = max(first - _EXCERPT_CONTEXT, 0), last + 1 + _EXCERPT_CONTEXT
    body = " ".join(text[begin:end].split())
    return ("…" if begin > 0 else "") + body + ("…" if end < len(text) else "")
