"""Carga tolerante: una config con errores arranca igual y dice qué ignoró.

El loader sigue siendo estricto; lo que hay acá REPARA cada capa de disco antes de que
la vea. Una clave que el schema no conoce o un valor que no valida se quita de la capa
(rige la capa anterior o el default) y queda anotado en un ``ConfigIssues`` que el caller
muestra. Nunca en silencio: eso es lo que arregló ``config-falla-ruidoso``.

Paran la carga (``UnsafeDefaultError``) solo los campos marcados en el schema con
``json_schema_extra=UNSAFE_DEFAULT`` o con un tipo que lleva la marca (``DataPath``): los que
con el default borran datos, abren otra base, amplían permisos o encienden un job. También para un typo de
uno de ellos, que de otro modo sería solo "una clave de más".

La capa de runtime (``config set``) no pasa por acá: un cambio nuevo se rechaza entero.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from difflib import get_close_matches
from functools import lru_cache
from typing import Any, Literal, get_args, get_origin

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo

from inaki.config.channels import registered_channel, registered_channels
from inaki.config.schema import AgentConfig, GlobalConfig
from inaki.config.schema._base import is_unsafe_default
from inaki.config.schema.channels import ChannelsGlobalConfig
from inaki.shared.errors import ConfigError

logger = logging.getLogger(__name__)

Path = tuple[str | int, ...]

_IDENTITY_FIELDS = frozenset({"id", "name", "description", "system_prompt"})
_GONE: Any = object()


class UnsafeDefaultError(ConfigError):
    """Un campo mal escrito cuyo default puede hacer daño: la carga no sigue."""


@dataclass(frozen=True)
class ConfigIssue:
    """Algo que la carga ignoró. Nunca muestra el valor escrito: puede ser una credencial.

    Dos avisos son el mismo si el error lo es, aunque haya cambiado lo que rige en su lugar
    (``consequence``): así editar otra capa no convierte en nuevo un aviso viejo.
    """

    where: str
    path: str
    detail: str
    consequence: str = field(default="", compare=False)
    fingerprint: int = field(default=0, repr=False)
    """Huella del valor ignorado: cambiar uno malo por otro malo sí es un aviso nuevo."""

    def __str__(self) -> str:
        text = f"{self.where}: {f'{self.path}: ' if self.path else ''}{self.detail}"
        return f"{text} {self.consequence}".rstrip()


class ConfigIssues:
    """Lo ignorado en una carga. Con ``echo=True`` cada aviso sale por stderr en el acto:
    es lo que usa el CLI, que no configura logging."""

    def __init__(self, *, echo: bool = False) -> None:
        self._items: list[ConfigIssue] = []
        self._echo = echo

    def add(
        self, where: str, path: str, detail: str, consequence: str = "", *, value: Any = None
    ) -> None:
        issue = ConfigIssue(where, path, detail, consequence, hash(repr(value)))
        if issue in self._items:
            return
        self._items.append(issue)
        if self._echo:
            print(f"Config ignorada — {issue}", file=sys.stderr)

    def log(self) -> None:
        """Vuelca lo juntado al log: el daemon carga antes de configurarlo."""
        for issue in self._items:
            logger.error("Config ignorada — %s", issue)

    def __iter__(self) -> Iterator[ConfigIssue]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)


# ---------------------------------------------------------------------------
# Lectura del schema
# ---------------------------------------------------------------------------

Shape = Literal["one", "list", "dict"]


def _nested(annotation: Any) -> tuple[Shape, type[BaseModel]] | None:
    """El modelo que contiene un campo y cómo: suelto, en lista o indexado por nombre."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return "one", annotation
    origin, args = get_origin(annotation), get_args(annotation)
    for arg in args:
        inner = _nested(arg)
        if inner is not None:
            if origin is list:
                return "list", inner[1]
            return ("dict", inner[1]) if origin is dict else inner
    return None


def _accepts_none(annotation: Any) -> bool:
    return type(None) in get_args(annotation)


def _all_fields(model: type[BaseModel], prefix: str = "") -> Iterator[tuple[str, str, FieldInfo]]:
    """``(nombre, path, campo)`` de todo el árbol."""
    for name, info in model.model_fields.items():
        yield name, f"{prefix}{name}", info
        nested = _nested(info.annotation)
        if nested is not None:
            yield from _all_fields(nested[1], f"{prefix}{name}.")


def unsafe_default_paths(model: type[BaseModel]) -> frozenset[str]:
    """Paths punteados de los campos que paran la carga si están mal escritos."""
    return frozenset(path for _, path, info in _all_fields(model) if is_unsafe_default(info))


@lru_cache(maxsize=1)
def _unsafe_by_name() -> Mapping[str, str]:
    """``data_dir`` → ``app.data_dir``: para reconocer la clave escrita en otro nivel.

    Solo nombres que significan una cosa: ``enabled`` o ``model`` están en muchos bloques.
    """
    fields = [*_all_fields(AgentConfig), *_all_fields(GlobalConfig)]
    ambiguous = {name for name, _, info in fields if not is_unsafe_default(info)}
    return {name: path for name, path, _ in fields if name not in ambiguous}


def _unsafe_in(value: Any, model: type[BaseModel], prefix: str) -> str | None:
    """El primer campo peligroso que declara ``value``, aunque esté mal escrito."""
    if not isinstance(value, Mapping):
        if value is None:
            return None
        # Un escalar donde va el bloque (``backup: 0``): no se sabe qué campo quiso fijar.
        return next(
            (f"{prefix}.{n}" for n, f in model.model_fields.items() if is_unsafe_default(f)), None
        )
    for key, sub in value.items():
        found = _unsafe_match(str(key), sub, model.model_fields, prefix)
        if found:
            return found
    return None


def _unsafe_match(
    name: str, value: Any, fields: Mapping[str, FieldInfo], prefix: str
) -> str | None:
    candidates = [name] if name in fields else _similar(name, fields)
    for candidate in candidates:
        path = f"{prefix}.{candidate}" if prefix else candidate
        if is_unsafe_default(fields[candidate]):
            return path
        nested = _nested(fields[candidate].annotation)
        # Sin nombre exacto, un escalar no alcanza para suponer que quiso ser ese bloque.
        if nested is not None and (candidate == name or isinstance(value, Mapping)):
            items: Iterable[Any] = [value]
            if nested[0] != "one":
                items = value.values() if isinstance(value, Mapping) else ()
            for item in items:
                found = _unsafe_in(item, nested[1], path)
                if found:
                    return found
    return None


def _similar(name: str, known: Iterable[str]) -> list[str]:
    return get_close_matches(name, sorted(known), n=3, cutoff=0.6)


def _dotted(path: Path) -> str:
    return ".".join(str(p) for p in path)


# ---------------------------------------------------------------------------
# Reparación de una capa
# ---------------------------------------------------------------------------


class _LayerRepair:
    """Quita de UNA capa lo que el loader rechazaría.

    ``complete=False``: la capa es un delta y lo que le falta lo puede poner otra, así que
    un campo obligatorio ausente o una contradicción entre campos no se juzgan todavía.
    ``base`` es lo que hay debajo, para decir qué valor queda rigiendo.
    """

    def __init__(
        self, where: str, issues: ConfigIssues, *, complete: bool, base: Mapping[str, Any]
    ) -> None:
        self._where = where
        self._issues = issues
        self._complete = complete
        self._base = base

    # -- claves ----------------------------------------------------------------

    def unknown(
        self, path: Path, value: Any, fields: Mapping[str, FieldInfo], known: Iterable[str]
    ) -> None:
        name = str(path[-1])
        unsafe = _unsafe_match(name, value, fields, _dotted(path[:-1]))
        if unsafe is None and not isinstance(value, Mapping):
            unsafe = _unsafe_by_name().get(name)
        if unsafe is not None:
            self._stop(path, "no existe", unsafe)
        similar = _similar(name, known)
        suggestion = f" ¿Quisiste decir '{similar[0]}'?" if similar else ""
        self._issues.add(
            self._where, _dotted(path), f"no existe y se ignora.{suggestion}", value=value
        )

    def no_effect(self, path: Path, detail: str) -> None:
        self._issues.add(self._where, _dotted(path), f"{detail} Acá no tiene efecto y se ignora.")

    def _stop(self, path: Path, problem: str, unsafe: str) -> None:
        raise UnsafeDefaultError(
            f"{self._where}: {_dotted(path)}: {problem}. Inaki no sigue con el valor por defecto "
            f"de '{unsafe}' porque puede hacer daño (borrar datos, abrir otra base, "
            f"ampliar permisos o encender algo que quisiste apagar): "
            f"corregilo o borrá la línea."
        )

    # -- un campo del schema ------------------------------------------------------

    def field(self, path: Path, value: Any, info: FieldInfo) -> Any:
        """``value`` reparado, o ``_GONE`` si no queda nada que declarar."""
        nested = _nested(info.annotation)
        if nested is not None:
            if value is None and not _accepts_none(info.annotation):
                return _GONE  # `llm:` sin nada debajo: no declara nada
            value = self._prune_nested(path, value, nested)
        return self.values(path, value, info)

    def _prune_nested(self, path: Path, value: Any, nested: tuple[Shape, type[BaseModel]]) -> Any:
        shape, model = nested
        if shape == "one":
            return self._prune(path, value, model) if isinstance(value, dict) else value
        if shape == "list" and isinstance(value, list):
            return [
                self._prune((*path, i), item, model) if isinstance(item, dict) else item
                for i, item in enumerate(value)
            ]
        if shape == "dict" and isinstance(value, dict):
            return {
                key: self._prune((*path, str(key)), item, model) if isinstance(item, dict) else item
                for key, item in value.items()
            }
        return value

    def _prune(self, path: Path, raw: dict, model: type[BaseModel]) -> dict:
        """El bloque sin las claves que su modelo no declara."""
        clean: dict = {}
        for key, value in raw.items():
            info = model.model_fields.get(key) if isinstance(key, str) else None
            here = (*path, str(key))
            if info is None:
                if model.model_config.get("extra") == "forbid":
                    self.unknown(here, value, model.model_fields, model.model_fields)
                else:
                    clean[key] = value
                continue
            nested = _nested(info.annotation)
            if nested is not None:
                if value is None and not _accepts_none(info.annotation):
                    continue
                value = self._prune_nested(here, value, nested)
            clean[key] = value
        return clean

    # -- valores ------------------------------------------------------------------

    def block(self, path: Path, raw: dict, model: type[BaseModel]) -> Any:
        """Un bloque cuyo modelo no es un campo de la raíz (canales, listeners)."""
        return self.values(path, self._prune(path, raw, model), FieldInfo(annotation=model))

    def values(self, path: Path, value: Any, info: FieldInfo) -> Any:
        """Quita, de a uno, los valores que no validan."""
        nested = _nested(info.annotation)
        if nested is not None and nested[0] == "dict" and isinstance(value, dict):
            # `groq: null` es legítimo (vacía lo heredado), pero el modelo no lo acepta.
            nulls = {k: None for k, v in value.items() if v is None}
            if nulls:
                rest = self.values(path, {k: v for k, v in value.items() if k not in nulls}, info)
                return nulls if rest is _GONE else {**rest, **nulls}
        adapter: TypeAdapter[Any] = TypeAdapter(info.annotation or Any)
        while True:
            try:
                adapter.validate_python(value)
                return value
            except ValidationError as exc:
                bad = next(
                    (
                        (trail, err)
                        for err in exc.errors(include_url=False, include_input=False)
                        if (trail := self._trail(value, err)) is not None
                    ),
                    None,
                )
            if bad is None:
                return value
            trail, err = bad
            self._invalid(path, trail, value, info, err)
            if not trail:
                return _GONE
            value = _without(value, trail)

    def _trail(self, value: Any, err: Mapping[str, Any]) -> Path | None:
        """Qué hay que quitar para que ``err`` desaparezca; ``None`` si le toca a otra capa."""
        loc: Path = err["loc"]
        missing = err["type"] == "missing"
        if missing:
            loc = loc[:-1]
        trail: list[str | int] = []
        node = value
        for segment in loc:
            present = (isinstance(node, dict) and segment in node) or (
                isinstance(node, list) and isinstance(segment, int) and segment < len(node)
            )
            if not present:
                break
            trail.append(segment)
            node = node[segment]
        if not self._complete and (missing or isinstance(node, dict)):
            return None
        return tuple(trail)

    def _invalid(
        self, path: Path, trail: Path, value: Any, info: FieldInfo, err: Mapping[str, Any]
    ) -> None:
        full = (*path, *trail)
        node, field, unsafe = value, info, None
        for depth, segment in enumerate((None, *trail)):
            if segment is not None:
                node = node[segment]
                nested = _nested(field.annotation)
                if nested is not None and segment in nested[1].model_fields:
                    field = nested[1].model_fields[str(segment)]
                elif nested is not None and nested[0] != "one":
                    field = FieldInfo(annotation=nested[1])
            if is_unsafe_default(field):
                unsafe = _dotted((*path, *trail[:depth]))
        nested = _nested(field.annotation)
        if unsafe is None and nested is not None:
            unsafe = _unsafe_in(node, nested[1], _dotted(full))
        secret = bool(_extra(field).get("secret"))
        reason = "valor inválido" if secret else _reason(err)
        if unsafe is not None:
            self._stop(full, reason, unsafe)
        self._issues.add(
            self._where,
            _dotted(full),
            f"{reason}.",
            self._consequence(full, trail, field, secret),
            value=node,
        )

    def _consequence(self, full: Path, trail: Path, field: FieldInfo, secret: bool) -> str:
        if trail and isinstance(trail[-1], int):
            return "Se ignora ese elemento."
        if secret or _nested(field.annotation) is not None:
            return "Se ignora."
        node: Any = self._base
        for segment in full:
            if not isinstance(node, Mapping) or segment not in node:
                node = field.get_default(call_default_factory=True)
                break
            node = node[segment]
        return f"Se ignora y rige {node!r}."


def _extra(field: FieldInfo) -> Mapping[str, Any]:
    extra = field.json_schema_extra
    return extra if isinstance(extra, Mapping) else {}


def _reason(err: Mapping[str, Any]) -> str:
    if err["type"] == "missing":
        return f"le falta '{err['loc'][-1]}', que es obligatorio"
    return str(err["msg"]).removeprefix("Value error, ").rstrip(".")


def _without(value: Any, trail: Path) -> Any:
    """Copia de ``value`` sin lo que hay en ``trail``."""
    head, *rest = trail
    copy: Any = dict(value) if isinstance(value, dict) else list(value)
    if rest:
        copy[head] = _without(value[head], tuple(rest))
    else:
        del copy[head]
    return copy


# ---------------------------------------------------------------------------
# Las tres capas que repara el loader
# ---------------------------------------------------------------------------


def repair_global(raw: dict, where: str, issues: ConfigIssues) -> dict:
    """``global.yaml`` sin lo que no carga. Es la base: se juzga completo."""
    repair = _LayerRepair(where, issues, complete=True, base={})
    clean: dict = {}
    for key, value in raw.items():
        name = str(key)
        info = GlobalConfig.model_fields.get(name)
        if info is None:
            repair.unknown((name,), value, GlobalConfig.model_fields, GlobalConfig.model_fields)
            continue
        if name == "channels":
            # Los adapters son defaults que completa cada agente: todavía no se juzgan enteros.
            partial = _LayerRepair(where, issues, complete=False, base={})
            value = _channels(partial, value, flags=ChannelsGlobalConfig)
        elif name == "listeners":
            value = _listeners(repair, value)
        else:
            value = repair.field((name,), value, info)
        if value is not _GONE:
            clean[name] = value
    return clean


def repair_agent(
    raw: dict,
    where: str,
    issues: ConfigIssues,
    *,
    base: Mapping[str, Any],
    global_only: Mapping[str, frozenset[str]],
    is_sub: bool = False,
) -> dict:
    """El delta de un agente sin lo que no carga. ``global_only``: campos del arnés por bloque.

    En un sub-agente un bloque puede llevar ``inherit``, que no es del schema: es la
    instrucción que la delegación resuelve contra el caller, y se conserva.
    """
    repair = _LayerRepair(where, issues, complete=False, base=base)
    clean: dict = {}
    for key, value in raw.items():
        name = str(key)
        info = AgentConfig.model_fields.get(name)
        if name in _IDENTITY_FIELDS:
            clean[name] = value
            continue
        if info is None:
            if name in GlobalConfig.model_fields:
                repair.no_effect((name,), "es config de nivel GLOBAL, va en config/global.yaml.")
                continue
            known = {*GlobalConfig.model_fields, *AgentConfig.model_fields}
            repair.unknown((name,), value, AgentConfig.model_fields, known)
            continue
        inherit: dict = {}
        if isinstance(value, dict):
            if is_sub and isinstance(value.get("inherit"), bool):
                inherit = {"inherit": value["inherit"]}
                value = {k: v for k, v in value.items() if k != "inherit"}
            for field in sorted(global_only.get(name, frozenset()) & value.keys()):
                repair.no_effect(
                    (name, field), "es config de nivel GLOBAL, va en config/global.yaml."
                )
                value = {k: v for k, v in value.items() if k != field}
        if name == "channels":
            value = _channels(repair, value, flags=None)
        else:
            value = repair.field((name,), value, info)
        if inherit:
            value = {**inherit, **(value if isinstance(value, dict) else {})}
        if value is not _GONE:
            clean[name] = value
    return clean


def repair_merged_agent(
    merged: dict,
    where: str,
    issues: ConfigIssues,
    *,
    global_only: Mapping[str, frozenset[str]],
) -> dict:
    """La config del agente YA mergeada: lo que solo se puede juzgar con todas las capas
    (un obligatorio que nadie puso, dos campos que se contradicen) apaga su bloque."""
    repair = _LayerRepair(where, issues, complete=True, base={})
    clean = dict(merged)
    for name, info in AgentConfig.model_fields.items():
        if name in _IDENTITY_FIELDS or name not in merged:
            continue
        value = merged[name]
        if name == "channels":
            value = dict(value or {})
            for channel, block in list(value.items()):
                registered = registered_channel(channel)
                if registered is None or not isinstance(block, dict):
                    continue
                fixed = repair.values(
                    (name, channel), block, FieldInfo(annotation=registered.model)
                )
                if fixed is _GONE:
                    del value[channel]
                else:
                    value[channel] = fixed
            clean[name] = value
            continue
        hidden: dict = {}
        if isinstance(value, dict):
            hidden = {k: v for k, v in value.items() if k in global_only.get(name, frozenset())}
            value = {k: v for k, v in value.items() if k not in hidden}
        fixed = repair.values((name,), value, info)
        if fixed is _GONE:
            del clean[name]
        else:
            clean[name] = {**hidden, **fixed} if isinstance(fixed, dict) else fixed
    return clean


def _channels(repair: _LayerRepair, value: Any, *, flags: type[BaseModel] | None) -> Any:
    """``channels``: adapters por nombre y, solo en el global, flags transversales."""
    if value is None:
        return _GONE
    if not isinstance(value, dict):
        repair.no_effect(("channels",), "se esperaba un bloque de config.")
        return _GONE
    clean: dict = {}
    flag_fields = ChannelsGlobalConfig.model_fields
    for key, block in value.items():
        name = str(key)
        path: Path = ("channels", name)
        registered = registered_channel(name)
        if name in flag_fields:
            if flags is None:
                repair.no_effect(path, "es config de nivel GLOBAL, va en config/global.yaml.")
                continue
            fixed = repair.values(path, block, flag_fields[name])
        elif registered is None:
            repair.unknown(path, block, {}, [*registered_channels(), *flag_fields])
            continue
        elif block is None:
            # En un agente `telegram: null` quita lo heredado; en el global no dice nada.
            fixed = None if flags is None else _GONE
        elif not isinstance(block, dict):
            repair.no_effect(path, "se esperaba un bloque de config.")
            continue
        else:
            fixed = repair.block(path, block, registered.model)
        if fixed is not _GONE:
            clean[name] = fixed
    return clean


def _listeners(repair: _LayerRepair, value: Any) -> Any:
    if value is None:
        return _GONE
    if not isinstance(value, dict):
        repair.no_effect(("listeners",), "se esperaba un bloque de config.")
        return _GONE
    models = {
        n: c.global_model for n, c in registered_channels().items() if c.global_model is not None
    }
    clean: dict = {}
    for key, block in value.items():
        name = str(key)
        path: Path = ("listeners", name)
        model = models.get(name)
        if model is None:
            repair.unknown(path, block, {}, models)
            continue
        if block is not None and not isinstance(block, dict):
            repair.no_effect(path, "se esperaba un bloque de config.")
            continue
        fixed = repair.block(path, block or {}, model)
        if fixed is not _GONE:
            clean[name] = fixed
    return clean
