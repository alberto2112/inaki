"""Introspección del schema de configuración — lo que el schema SABE de sí mismo.

Deriva del schema Pydantic (``GlobalConfig`` / ``AgentConfig``) las tres cosas
que cualquier vista de config necesita y que ``core/`` no puede conocer:

1. **Los defaults** — lo que el runtime aplica cuando nadie declara nada. Sin
   ellos, una vista solo muestra lo escrito en los YAML y no lo que el sistema
   realmente usa.
2. **Qué campos son credenciales** — las rutas marcadas con ``secret`` en el
   schema, para redactarlas. Un campo es secreto por su marca en el schema, no
   por el fichero donde está escrito.
3. **Qué campos no se cambian en runtime** — secretos, campos de ruta y los
   marcados con ``fijo_en_runtime`` (``paths_fixed_at_runtime``), para que
   ``config set`` los rechace sin una lista de strings aparte.

Vive en ``inaki/config`` porque acá el schema es conocido de primera mano y
porque tiene DOS consumidores, ambos composition roots: la CLI
(``inaki config show``) y el container (la tool ``config`` que el LLM invoca).
Tenerlo en uno de los dos obligaría al otro a importarlo al revés.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel


def schema_defaults() -> dict[str, Any]:
    """Config que el schema aplica cuando nadie declara nada.

    Es la capa base del dump: sin ella, ``config show`` solo mostraría lo
    escrito en los YAML y no lo que el runtime realmente usa.

    Los bloques marcados como requeridos (``llm``, ``memories``, …) también
    entran: el loader los materializa SIEMPRE con ``Modelo(**merged.get(x, {}))``,
    así que su "obligatoriedad" es estructural y no llega nunca al operador.
    Omitirlos dejaría fuera del dump justamente los campos más consultados.
    """
    from inaki.config import AgentConfig, GlobalConfig

    defaults: dict[str, Any] = {}
    for model in (GlobalConfig, AgentConfig):
        for name, field in model.model_fields.items():
            if name in defaults:
                continue
            value = _field_default(field)
            if value is not None:
                defaults[name] = value
    return defaults


@dataclass(frozen=True)
class SchemaField:
    """Lo que el schema sabe de un campo: la ayuda que cualquier UI de config muestra."""

    path: str
    kind: str
    doc: str
    default: Any
    secret: bool


def schema_fields() -> list[SchemaField]:
    """Metadata por path de TODOS los campos del schema, incluidos los de canales y providers.

    Sale del mismo schema que ``config-reference.md``: la ayuda que ve el operador
    en una UI es la del doc, por construcción. Los dicts indexados por el
    operador (``providers``, ``channels``) van con comodín ``*`` en la clave.
    """
    from inaki.config import AgentConfig, GlobalConfig, ProviderConfig
    from inaki.config.channels import registered_channels
    from inaki.config.docs import type_str

    output: dict[str, SchemaField] = {}

    def _walk(model: type[BaseModel], prefix: str, seen: tuple[type, ...]) -> None:
        if model in seen:
            return
        for name, field in model.model_fields.items():
            path = f"{prefix}{name}"
            submodels = _submodels_of(field.annotation)
            extra = field.json_schema_extra or {}
            secret = isinstance(extra, dict) and bool(extra.get("secret"))
            if path not in output:
                output[path] = SchemaField(
                    path=path,
                    kind=type_str(field.annotation).replace("\\|", "|"),
                    doc=inspect.cleandoc(field.description or ""),
                    default=_field_default(field) if not submodels else None,
                    secret=secret,
                )
            for sub in submodels:
                _walk(sub, f"{path}.", seen + (model,))

    for root in (GlobalConfig, AgentConfig):
        _walk(root, "", ())
    _walk(ProviderConfig, "providers.*.", ())
    for channel, registered in registered_channels().items():
        _walk(registered.model, f"channels.{channel}.", ())
        if registered.global_model is not None:
            _walk(registered.global_model, f"listeners.{channel}.", ())
    return sorted(output.values(), key=lambda c: c.path)


def _submodels_of(annotation: Any) -> list[type[BaseModel]]:
    """Modelos anidados directos o en ``X | None``; un ``dict[str, X]`` no se desciende."""
    from typing import get_args, get_origin

    if get_origin(annotation) is dict:
        return []
    candidates = [annotation, *get_args(annotation)]
    return [c for c in candidates if inspect.isclass(c) and issubclass(c, BaseModel)]


def _field_default(field: Any) -> Any:
    """Default efectivo de un campo, o ``None`` si no tiene uno representable."""
    if not field.is_required():
        value = field.get_default(call_default_factory=True)
        return value.model_dump() if isinstance(value, BaseModel) else value

    # Requerido: si su tipo es un modelo instanciable sin argumentos, el loader
    # lo construye así. Un requerido escalar (``id``, ``name``) no tiene default.
    annotation = field.annotation
    if inspect.isclass(annotation) and issubclass(annotation, BaseModel):
        try:
            return annotation().model_dump()
        except Exception:
            return None
    return None


def secret_paths() -> frozenset[str]:
    """Rutas punteadas de los campos marcados como credenciales en el schema.

    Usa ``*`` para los dicts indexados por nombre (``providers.*.api_key``,
    ``channels.*.token``): esas claves las pone el operador, no el schema.
    """
    from inaki.config import AgentConfig, GlobalConfig
    from inaki.config.channels import registered_channels

    found: set[str] = set()

    def _walk(model: type[BaseModel], prefix: str, seen: set[type]) -> None:
        if model in seen:
            return
        seen.add(model)
        for name, field in model.model_fields.items():
            extra = field.json_schema_extra or {}
            if isinstance(extra, dict) and extra.get("secret"):
                found.add(f"{prefix}{name}")
            for sub in _submodels(field.annotation):
                _walk(sub, f"{prefix}{name}.", seen)

    def _submodels(annotation: Any) -> list[type[BaseModel]]:
        from typing import get_args, get_origin

        # Un dict indexado (``providers: dict[str, ProviderConfig]``) NO se
        # recorre acá: su path real lleva una clave que pone el operador, así
        # que se cubre aparte con comodín. Descender daría ``providers.api_key``,
        # un path que no existe en ningún YAML.
        if get_origin(annotation) is dict:
            return []
        candidates = [annotation, *get_args(annotation)]
        return [c for c in candidates if inspect.isclass(c) and issubclass(c, BaseModel)]

    seen: set[type] = set()
    for root in (GlobalConfig, AgentConfig):
        _walk(root, "", seen)

    # `providers` y `channels` son dicts indexados por una clave del operador:
    # la recursión por anotaciones no puede nombrarlas, así que van con comodín.
    from inaki.config import ProviderConfig

    for name, field in ProviderConfig.model_fields.items():
        extra = field.json_schema_extra or {}
        if isinstance(extra, dict) and extra.get("secret"):
            found.add(f"providers.*.{name}")

    for channel, registered in registered_channels().items():
        _collect_nested_secrets(registered.model, f"channels.{channel}.", found)
        if registered.global_model is not None:
            _collect_nested_secrets(registered.global_model, f"listeners.{channel}.", found)

    return frozenset(found)


def _collect_nested_secrets(
    model: type[BaseModel], prefix: str, target: set[str], seen: set[type] | None = None
) -> None:
    """Igual que el recorrido de arriba pero arrancando en un modelo de canal."""
    from typing import get_args

    seen = seen if seen is not None else set()
    if model in seen:
        return
    seen.add(model)
    for name, field in model.model_fields.items():
        extra = field.json_schema_extra or {}
        if isinstance(extra, dict) and extra.get("secret"):
            target.add(f"{prefix}{name}")
        for candidate in (field.annotation, *get_args(field.annotation)):
            if inspect.isclass(candidate) and issubclass(candidate, BaseModel):
                _collect_nested_secrets(candidate, f"{prefix}{name}.", target, seen)


def paths_fixed_at_runtime() -> frozenset[str]:
    """Rutas punteadas que ``config set`` NO puede cambiar en runtime.

    La respuesta sale del SCHEMA, no de una lista de strings. Un path es fijo por
    tres vías, todas declarativas:

    1. **Secretos** — la marca ``secret`` (ver ``secret_paths``).
    2. **Tipos de ruta** — ``RuntimePath``/``ExpandedPath``/``ExpandedPathList``
       llevan ``FIXED_AT_RUNTIME`` en su ``Annotated``. Un campo de ruta nuevo
       queda cubierto con solo usar el tipo.
    3. **Campos marcados** — ``Field(json_schema_extra={"fijo_en_runtime": True})``,
       con el porqué en su docstring.

    Un campo marcado arrastra a TODOS sus descendientes (``embedding`` ⇒
    ``embedding.model``): quien consulta el conjunto no tiene que razonar sobre
    ancestros. Usa ``*`` para las claves que pone el operador
    (``providers.*.base_url``) y los nombres de canal registrados, como
    ``secret_paths``.
    """
    from inaki.config import AgentConfig, GlobalConfig
    from inaki.config.channels import registered_channels

    found: set[str] = set(secret_paths())

    def _walk(model: type[BaseModel], prefix: str, seen: tuple[type, ...], inherited: bool) -> None:
        if model in seen:
            return
        for name, field in model.model_fields.items():
            path = f"{prefix}{name}"
            fixed = inherited or _field_fixed_at_runtime(field)
            if fixed:
                found.add(path)
            for sub in _nested_models(field.annotation):
                _walk(sub, f"{path}.", seen + (model,), fixed)
            # ``dict[str, X]``: la clave la pone el operador, así que va con comodín.
            for value in _values_of_dicts(field.annotation):
                if fixed:
                    found.add(f"{path}.*")
                for sub in _nested_models(value):
                    _walk(sub, f"{path}.*.", seen + (model,), fixed)

    for root in (GlobalConfig, AgentConfig):
        _walk(root, "", (), False)

    # ``AgentConfig.channels`` es un ``dict[str, Any]``: el schema raíz no nombra los
    # modelos de cada canal, los registra el canal. Si el bloque es fijo, sus campos también.
    if "channels" in found:
        for channel, registered in registered_channels().items():
            found.add(f"channels.{channel}")
            _walk(registered.model, f"channels.{channel}.", (), True)

    # ``GlobalConfig.listeners`` es un ``dict[str, Any]``: mismo caso que ``channels``.
    if "listeners" in found:
        for channel, registered in registered_channels().items():
            if registered.global_model is not None:
                found.add(f"listeners.{channel}")
                _walk(registered.global_model, f"listeners.{channel}.", (), True)

    return frozenset(found)


def _field_fixed_at_runtime(field: Any) -> bool:
    """El campo está marcado por su ``json_schema_extra`` o por la marca de su tipo."""
    from inaki.config.schema._base import FIXED_AT_RUNTIME

    extra = field.json_schema_extra or {}
    if isinstance(extra, dict) and extra.get("fijo_en_runtime"):
        return True
    return FIXED_AT_RUNTIME in field.metadata or _contains_marker(
        field.annotation, FIXED_AT_RUNTIME
    )


def _contains_marker(annotation: Any, mark: object) -> bool:
    """La marca aparece en el ``Annotated`` del tipo o de cualquiera de sus argumentos.

    ``list[RuntimePath]`` y ``ExpandedPath | None`` no suben la metadata a
    ``FieldInfo.metadata``: queda en el ``Annotated`` del ítem.
    """
    from typing import get_args

    return any(a is mark or _contains_marker(a, mark) for a in get_args(annotation))


def _values_of_dicts(annotation: Any) -> list[Any]:
    """Tipos de los VALORES de cada ``dict[str, V]`` que aparece en la anotación."""
    from typing import get_args, get_origin

    if get_origin(annotation) is dict:
        return [get_args(annotation)[1]]
    return [v for a in get_args(annotation) for v in _values_of_dicts(a)]


def _nested_models(annotation: Any) -> list[type[BaseModel]]:
    """Modelos que cuelgan de la anotación SIN pasar por un dict (``list[M]``, ``M | None``).

    Los ``dict[str, M]`` se descienden aparte, con comodín en la clave.
    """
    from typing import get_args, get_origin

    if get_origin(annotation) is dict:
        return []
    if inspect.isclass(annotation) and issubclass(annotation, BaseModel):
        return [annotation]
    return [m for a in get_args(annotation) for m in _nested_models(a)]
