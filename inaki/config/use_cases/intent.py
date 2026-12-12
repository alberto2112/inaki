"""Traducción de la intención de la UI a los primitivos del motor de merge.

El merge en sí vive en ``core/domain/config_merge`` — acá solo se traduce lo
que el setup TUI quiere decir sobre un campo a los tres primitivos que el motor
ya entiende:

| Intención de la UI | Primitivo del motor |
|---|---|
| ``INHERIT`` — "que lo herede de la capa previa" | ``SENTINEL_DELETE`` (saca la clave) |
| ``OVERRIDE_NULL`` — "quiero un null explícito" | ``None`` |
| ``OVERRIDE_VALUE`` — "quiero este valor" | el valor |

El tri-estado existe porque en un YAML "ausente" y "null" NO son lo mismo:
ausente hereda, null pisa con nada. La UI necesita poder pedir las dos cosas —
y también borrar, que es cómo se vuelve a "ausente".
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from inaki.config.merge import SENTINEL_DELETE, deep_merge

__all__ = [
    "SENTINEL_DELETE",
    "TristateField",
    "TristateValue",
    "deep_merge_with_deletions",
    "resolve_tristates",
]


class TristateValue(str, Enum):
    """
    Tri-estado para campos que distinguen ausente vs null vs valor explícito.

    Aplica a ``memories.llm.*`` en la config de agentes y, de forma general, a
    cualquier borrado de clave por path:
    - ``INHERIT`` → campo ausente del YAML (hereda de la capa previa).
    - ``OVERRIDE_VALUE`` → campo presente con valor explícito.
    - ``OVERRIDE_NULL`` → campo presente con valor ``null``.
    """

    INHERIT = "inherit"
    OVERRIDE_VALUE = "valor"
    OVERRIDE_NULL = "null"


class TristateField:
    """Envuelve un valor con su modo tri-estado."""

    def __init__(self, mode: TristateValue, value: Any = None) -> None:
        self.mode = mode
        self.value = value


def resolve_tristates(changes: dict[str, Any]) -> dict[str, Any]:
    """
    Recorre ``cambios`` y reemplaza ``TristateField`` por su valor efectivo
    o por ``SENTINEL_DELETE`` si el modo es INHERIT.
    """
    result: dict[str, Any] = {}
    for k, v in changes.items():
        if isinstance(v, TristateField):
            if v.mode == TristateValue.INHERIT:
                result[k] = SENTINEL_DELETE
            elif v.mode == TristateValue.OVERRIDE_NULL:
                result[k] = None
            else:
                result[k] = v.value
        elif isinstance(v, dict):
            result[k] = resolve_tristates(v)
        else:
            result[k] = v
    return result


# El carril de edición usa exactamente el mismo merge que el de carga: el
# sentinel de borrado ya es parte de la semántica del motor, no un añadido de
# esta capa. El alias conserva el nombre histórico de los use cases.
deep_merge_with_deletions = deep_merge
