"""Motor ÚNICO de merge de capas de configuración.

Antes de este módulo convivían cinco mecanismos con semánticas parecidas pero
no idénticas, y ninguno sabía de los otros:

| Mecanismo | Dónde vivía | Qué sabía hacer de más / de menos |
|---|---|---|
| ``_deep_merge`` | ``infrastructure/config_loader.py`` | carril de carga; NO sabía borrar claves |
| ``_deep_merge`` | ``core/use_cases/config/get_effective_config.py`` | copia literal del anterior |
| ``deep_merge_with_deletions`` | ``core/use_cases/config/_merge.py`` | carril de edición; SÍ borra vía sentinel |
| ``resolve_inherit`` | ``infrastructure/config_loader.py`` | herencia opt-in por bloque |
| ``build_ephemeral_child`` | ``infrastructure/container.py`` (hoy ``inaki/agents/wiring.py``) | 5ª capa en runtime, invisible a toda UI |

Que "ausente" y "borrado" se expresaran distinto según el carril fue lo que
obligó al setup TUI a inventar un tri-estado propio para poder decir "borrá esta
clave": el carril de carga no tenía forma de expresarlo.

## Dirección del merge — la invariante que no se negocia

``global.yaml`` es la **base**; cada capa siguiente **completa o pisa** los
campos que declara, y solo esos. El orden es siempre base → override, nunca al
revés, y lo mismo vale para el builder de sub-agentes efímeros (el padre es
base, el hijo pisa).

## Semántica — tabla única

| Caso | Resultado |
|---|---|
| dict ⊕ dict | merge recursivo (la clave ausente en override se hereda) |
| clave ausente en override | hereda el valor de base |
| lista ⊕ lista | **reemplazo total** — nunca concatena ni mergea por índice |
| ``None`` explícito | pisa (es "desactivar", no "ausente") |
| ``SENTINEL_DELETE`` | borra la clave del resultado |
| escalar ⊕ dict (o al revés) | **error ruidoso** — antes era reemplazo silencioso |

El footgun de las listas es real y conocido: ``knowledge.sources`` es una lista
de dicts, así que una capa que la redefina pierde TODAS las fuentes de la capa
anterior — no hay merge por ``id``. Está documentado, no resuelto: resolverlo
pide una clave de identidad por tipo de lista, y hoy ninguna la declara.

Este módulo es dominio puro: sin I/O, sin YAML, sin pydantic.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from inaki.shared.errors import ConfigError

__all__ = [
    "SENTINEL_DELETE",
    "Layer",
    "MergedConfig",
    "deep_merge",
    "merge_layers",
    "resolver_inherit",
]


class _SentinelDelete:
    """Marca "borrá esta clave", distinta de "no la toques" y de ``None``."""

    _instance: "_SentinelDelete | None" = None

    def __new__(cls) -> "_SentinelDelete":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "<SENTINEL_ELIMINAR>"

    def __bool__(self) -> bool:
        return False


SENTINEL_DELETE = _SentinelDelete()
"""Sentinel de borrado. Un ``None`` significa "escribí null"; esto significa
"sacá la clave", que es lo que hace que el valor vuelva a heredarse."""


def _is_shape_conflict(previous: Any, new_value: Any) -> bool:
    """``True`` si ``nuevo`` reemplaza a ``previo`` cambiando de forma.

    ``None`` nunca es conflicto: apagar un bloque (``transcription: null``) o
    encenderlo desde nada son operaciones legítimas y explícitas.
    """
    if previous is None or new_value is None:
        return False
    return isinstance(previous, dict) != isinstance(new_value, dict)


def _format_path(path: tuple[str, ...]) -> str:
    return ".".join(path) if path else "(raíz)"


def deep_merge(
    base: dict,
    override: dict,
    *,
    _path: tuple[str, ...] = (),
) -> dict:
    """Mergea ``override`` sobre ``base`` según la tabla de semántica del módulo.

    No muta los argumentos. Ver el docstring del módulo para el detalle de cada
    caso; el resumen operativo es: los dicts se funden, todo lo demás se pisa,
    el sentinel borra, y cambiar la forma de una clave entre capas es un error.

    Raises:
        ConfigError: si una clave pasa de escalar a dict (o al revés) entre capas.
    """
    result = dict(base)
    for key, value in override.items():
        sub_path = _path + (str(key),)

        if value is SENTINEL_DELETE:
            result.pop(key, None)
            continue

        previous = result.get(key)
        if isinstance(previous, dict) and isinstance(value, dict):
            result[key] = deep_merge(previous, value, _path=sub_path)
            continue

        if key in result and _is_shape_conflict(previous, value):
            expected = "un bloque de config (mapa)" if isinstance(previous, dict) else "un valor"
            received = "un bloque de config (mapa)" if isinstance(value, dict) else "un valor"
            raise ConfigError(
                f"Conflicto de tipos en '{_format_path(sub_path)}': una capa declara {expected} "
                f"y otra {received}. Una clave no puede cambiar de forma entre capas — "
                f"revisá cuál de las dos está mal escrita."
            )

        result[key] = value
    return result


@dataclass(frozen=True)
class Layer:
    """Una capa con nombre, para poder decir DE DÓNDE salió cada valor."""

    name: str
    data: dict


@dataclass(frozen=True)
class MergedConfig:
    """Resultado del merge con la procedencia de cada hoja.

    ``procedencia`` mapea el path punteado de cada hoja al nombre de la capa que
    la aportó (``"llm.model"`` → ``"agent"``). Es lo que permite responder
    "¿de dónde sale este valor?" sin volver a abrir los ficheros.
    """

    data: dict
    provenance: dict[str, str]


def _record_provenance(
    value: Any,
    path: tuple[str, ...],
    layer: str,
    target: dict[str, str],
) -> None:
    """Anota ``capa`` como origen de cada hoja bajo ``valor``."""
    if isinstance(value, dict) and value:
        for key, sub in value.items():
            _record_provenance(sub, path + (str(key),), layer, target)
    else:
        # Las hojas incluyen los dicts VACÍOS: declarar `groups: {}` es una
        # decisión del operador y tiene origen, aunque no tenga contenido.
        target[_format_path(path)] = layer


def _prune_provenance(target: dict[str, str], path: tuple[str, ...]) -> None:
    """Olvida la procedencia de un subárbol borrado por el sentinel."""
    prefix = _format_path(path)
    for key in [k for k in target if k == prefix or k.startswith(prefix + ".")]:
        del target[key]


def merge_layers(layers: Sequence[Layer] | Iterable[Layer]) -> MergedConfig:
    """Mergea las capas EN ORDEN (la primera es la base) y rastrea el origen.

    El orden importa y es siempre el mismo que el del sistema: ``global.yaml``
    primero, después las capas que completan o pisan.

    Raises:
        ConfigError: si una clave cambia de forma entre capas (con el nombre de
            la capa que introdujo el conflicto).
    """
    data: dict = {}
    provenance: dict[str, str] = {}

    for layer in layers:
        if not layer.data:
            continue
        try:
            data = deep_merge(data, layer.data)
        except ConfigError as exc:
            raise ConfigError(f"{exc} (al aplicar la capa '{layer.name}')") from exc
        _trace_layer(layer, data, provenance)

    return MergedConfig(data=data, provenance=provenance)


def _trace_layer(layer: Layer, data: dict, provenance: dict[str, str]) -> None:
    """Actualiza ``procedencia`` con lo que aportó ``capa``, ya mergeado."""

    def _walk(node: Any, path: tuple[str, ...]) -> None:
        if node is SENTINEL_DELETE:
            _prune_provenance(provenance, path)
            return
        if isinstance(node, dict) and node:
            for key, sub in node.items():
                _walk(sub, path + (str(key),))
            return
        # Solo anotamos lo que realmente sobrevivió al merge: una clave que el
        # sentinel borró en la misma capa no tiene procedencia que registrar.
        if _exists_in(data, path):
            _record_provenance(node, path, layer.name, provenance)

    _walk(layer.data, ())


def _exists_in(data: dict, path: tuple[str, ...]) -> bool:
    node: Any = data
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return False
        node = node[key]
    return True


def resolver_inherit(child_raw: dict, parent_raw: dict) -> dict:
    """Resuelve el primitivo ``inherit`` por bloque top-level.

    Herencia **opt-in y por bloque**: cada bloque de ``child_raw`` que sea un
    dict con ``inherit: True`` se resuelve como ``deep_merge(bloque_del_padre,
    bloque_del_hijo)`` — el padre como base, el hijo pisando encima, igual que
    cualquier otra capa. Los bloques sin ``inherit`` (o con ``inherit: False``)
    quedan tal cual vinieron.

    La clave ``inherit`` SIEMPRE se strippea del resultado: es una instrucción
    de merge, no un dato de dominio, así que nunca debe llegar a un modelo.
    """
    result: dict = {}
    for key, value in child_raw.items():
        if not isinstance(value, dict) or "inherit" not in value:
            result[key] = value
            continue

        child_block = {k: v for k, v in value.items() if k != "inherit"}
        if value.get("inherit") is not True:
            result[key] = child_block
            continue

        parent_block = parent_raw.get(key)
        if not isinstance(parent_block, dict):
            parent_block = {}
        result[key] = deep_merge(parent_block, child_block, _path=(str(key),))
    return result
