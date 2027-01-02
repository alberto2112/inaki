"""Base del schema de configuración: tipos de path, base model y helpers.

``RuntimePath`` ancla paths relativos al home de la instancia; ``_ConfigBaseModel``
fija ``use_attribute_docstrings`` + ``extra="forbid"`` para TODO el schema.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from difflib import get_close_matches
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    JsonValue,
    model_validator,
)
from pydantic.fields import FieldInfo

from inaki.config.home import get_data_dir, get_inaki_home

logger = logging.getLogger(__name__)


def _expand_user_str(v: Any) -> Any:
    """Expand `~` in a string path. Non-strings pass through untouched."""
    if isinstance(v, str):
        return str(Path(v).expanduser())
    return v


def _expand_user_list(v: Any) -> Any:
    """Expand `~` in every string element of a list. Non-lists pass through."""
    if isinstance(v, list):
        return [str(Path(x).expanduser()) if isinstance(x, str) else x for x in v]
    return v


@dataclass(frozen=True)
class _FixedAtRuntime:
    """Marca de metadata: el campo que la lleva NO se cambia en runtime.

    Pydantic conserva en ``FieldInfo.metadata`` (o, dentro de ``list[...]`` /
    ``X | None``, en el ``Annotated`` del tipo del ítem) la metadata que no
    reconoce, así que la marca viaja con el TIPO y no con una lista de paths.
    La lee ``inaki.config.introspection.paths_fixed_at_runtime()``. Un campo de
    ruta nuevo queda cubierto con solo usar ``RuntimePath``/``ExpandedPath``.
    """


FIXED_AT_RUNTIME = _FixedAtRuntime()
"""Instancia única de la marca. Va dentro del ``Annotated`` de los tipos de ruta."""


ExpandedPath = Annotated[str, BeforeValidator(_expand_user_str), FIXED_AT_RUNTIME]
ExpandedPathList = Annotated[list[str], BeforeValidator(_expand_user_list), FIXED_AT_RUNTIME]


# Valores SQLite especiales que NO deben interpretarse como paths.
_SQLITE_SPECIAL = {":memory:"}


def _resolve_runtime_path(v: Any) -> Any:
    """
    Resuelve un path de runtime contra el home de instancia (`get_inaki_home()`).

    - Valores no-str pasan sin tocar (ya vienen normalizados).
    - Valores especiales de SQLite (`:memory:`) pasan tal cual.
    - Paths absolutos (incluyendo `~/...` tras expansión) se usan tal cual.
    - Paths relativos se anclan bajo el home de instancia (`get_inaki_home()`).
    """
    if not isinstance(v, str):
        return v
    if v in _SQLITE_SPECIAL:
        return v
    p = Path(v).expanduser()
    if p.is_absolute():
        return str(p)
    return str(get_inaki_home() / p)


RuntimePath = Annotated[str, BeforeValidator(_resolve_runtime_path), FIXED_AT_RUNTIME]


def _resolve_data_path(v: Any) -> Any:
    """
    Resuelve el fichero de una base de datos contra ``app.data_dir`` (`get_data_dir()`).

    Mismas reglas que ``RuntimePath`` salvo el ancla: un path relativo cuelga de
    ``data_dir``, no del home. La ruta se normaliza (``../mem/x.db`` → ``<home>/mem/x.db``)
    para que dos valores que nombran el mismo fichero resuelvan al mismo string.
    """
    if not isinstance(v, str):
        return v
    if v in _SQLITE_SPECIAL:
        return v
    p = Path(v).expanduser()
    if p.is_absolute():
        return os.path.normpath(p)
    return os.path.normpath(get_data_dir() / p)


@dataclass(frozen=True)
class _UnsafeDefaultType:
    """Gemela de ``UNSAFE_DEFAULT`` para tipos: todo campo que la lleva queda marcado."""


_UNSAFE_DEFAULT_TYPE = _UnsafeDefaultType()

DataPath = Annotated[
    str, BeforeValidator(_resolve_data_path), FIXED_AT_RUNTIME, _UNSAFE_DEFAULT_TYPE
]
"""Fichero de una base de datos: un path relativo se ancla en ``app.data_dir``."""

UNSAFE_DEFAULT: dict[str, JsonValue] = {"sin_default_seguro": True}
"""``json_schema_extra`` de un campo que, mal escrito, PARA la carga en vez de caer al default.

Para los pocos donde el default hace daño: borra datos, abre otra base, amplía permisos o
enciende algo que actúa solo cuando se quiso apagar
(``carga-tolerante``). Lo demás se ignora con un aviso."""


def is_unsafe_default(field: FieldInfo) -> bool:
    extra = field.json_schema_extra
    marked = isinstance(extra, dict) and bool(extra.get("sin_default_seguro"))
    return marked or _UNSAFE_DEFAULT_TYPE in field.metadata


# ---------------------------------------------------------------------------
# Base común de los modelos de configuración
# ---------------------------------------------------------------------------


class _ConfigBaseModel(BaseModel):
    """Base de TODOS los modelos de configuración del schema.

    Activa ``use_attribute_docstrings``: Pydantic captura el docstring que sigue
    a cada campo y lo expone como ``FieldInfo.description``. De este modo la
    ÚNICA fuente de verdad de la documentación de cada parámetro es su docstring
    acá — de ``description`` salen ``config-reference.md``, ``global.example.yaml``
    y cualquier UI de configuración. Sin este flag, los 130+ docstrings del schema
    no llegarían a ninguna herramienta y habría que leer el código para descubrir
    qué se puede configurar.

    Los ``model_config`` propios de las subclases (``extra="forbid"``,
    ``validate_default``, ``strict``...) se MERGEAN con este — no se pierden.

    Caveat de runtime: Pydantic lee la fuente vía ``inspect.getsource`` al
    definir la clase. Funciona con los ``.py`` presentes en disco (deploy actual:
    systemd + código fuente). Si en el futuro se empaqueta SIN fuentes (zipapp,
    solo ``.pyc``), revalidar que las descripciones se sigan poblando.

    Activa también ``extra="forbid"`` para TODO el schema: una clave que el
    modelo no declara es un typo del operador, y tragárselo en silencio hacía
    que el campo pareciera configurado sin estarlo. El validador de abajo se
    adelanta a Pydantic para nombrar la clave y sugerir la que quiso escribir.
    Que eso pare o no el arranque lo decide el loader: ``inaki/config/tolerance.py``.
    """

    model_config = ConfigDict(use_attribute_docstrings=True, extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _reject_unknown_keys(cls, data: Any) -> Any:
        """Convierte el "Extra inputs are not permitted" de Pydantic en algo accionable.

        Corre ANTES de la validación para poder nombrar el bloque, la clave
        sobrante y —cuando hay una parecida— el campo que el operador quiso
        escribir. El ``extra="forbid"`` de arriba queda como red: si un camino
        de construcción esquiva este validador, la clave se rechaza igual.
        """
        if not isinstance(data, dict):
            return data

        known = set(cls.model_fields)
        unknown = [k for k in data if isinstance(k, str) and k not in known]
        if not unknown:
            return data

        details = []
        for key in sorted(unknown):
            similar = get_close_matches(key, known, n=1, cutoff=0.6)
            suggestion = f" ¿Quisiste decir '{similar[0]}'?" if similar else ""
            details.append(f"'{key}'{suggestion}")

        valid = ", ".join(sorted(known)) or "(ninguna)"
        raise ValueError(
            f"{cls.__name__}: clave(s) desconocida(s): {'; '.join(details)}. "
            f"Claves válidas: {valid}."
        )
