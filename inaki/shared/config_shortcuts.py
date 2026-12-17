"""Slashes ``/model``, ``/effort`` y ``/temperature``: atajos de la tool ``config``.

Compartidos por los canales que los ofrecen (Telegram, gateway): sin argumentos son un
``get`` de sus paths de ``reading``; con ellos, un ``set`` de lo que devuelve ``write``.
Puro: ni canal ni tool, solo la traducción de argumentos a ``(path, valor)``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

EFFORT_OFF = frozenset({"off", "none", "null"})
"""Palabras con las que ``/effort`` desactiva el razonamiento (``reasoning_effort: null``)."""


def set_model(args: list[str]) -> tuple[str, Any]:
    """``<modelo>`` cambia solo ``llm.model``; ``<provider> <modelo>`` cambia los dos.

    Los dos van en UN solo ``set`` sobre el bloque ``llm``: el id de un modelo solo
    tiene sentido dentro de su provider, y dos ``set`` seguidos validarían (y
    reiniciarían el daemon con) un par intermedio que nadie pidió.
    """
    if len(args) == 1:
        return "llm.model", args[0]
    provider, model = args
    return "llm", {"provider": provider, "model": model}


def set_effort(args: list[str]) -> tuple[str, Any]:
    normalized = args[0].strip().lower()
    return "llm.reasoning_effort", None if normalized in EFFORT_OFF else normalized


def set_temperature(args: list[str]) -> tuple[str, Any]:
    # Coma decimal aceptada: es lo que sale natural en un teclado en español.
    return "llm.temperature", float(args[0].replace(",", "."))


@dataclass(frozen=True)
class ConfigShortcut:
    """Un slash que es atajo de la tool ``config``.

    ``reading`` son los paths que muestra sin argumentos; ``write`` traduce de 1 a
    ``max_args`` argumentos a ``(path, valor)`` del ``set`` (``ValueError`` si el valor
    no se puede interpretar).
    """

    command: str
    usage: str
    reading: tuple[str, ...]
    max_args: int
    write: Callable[[list[str]], tuple[str, Any]]


MODEL = ConfigShortcut("/model", "[provider] <modelo>", ("llm.provider", "llm.model"), 2, set_model)
EFFORT = ConfigShortcut("/effort", "<nivel|off>", ("llm.reasoning_effort",), 1, set_effort)
TEMPERATURE = ConfigShortcut("/temperature", "<valor>", ("llm.temperature",), 1, set_temperature)
