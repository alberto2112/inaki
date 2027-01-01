"""Lo que un dispositivo DECLARA: sus tools y a qué agentes se las otorga.

El servidor no conoce de antemano ninguna tool de dispositivo: cada app manda la definición de
las suyas (``PUT /v1/device/toolset``) y el agente ve esa definición. Así un cliente nuevo
ofrece herramientas sin tocar el servidor.

Una descripción escrita por un cliente entra en las instrucciones del modelo. Por eso acá se
valida todo lo que llega (topes, nombres, forma del schema) y ``device_tools`` decide quién la
ve: el dueño del dispositivo, y otro operador si se lo comparten y lo elige en un chat. Una tool mal declarada se ignora con su motivo; las demás
del mismo anuncio valen.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, TypeGuard

MAX_TOOLS = 50
MAX_DESCRIPTION_CHARS = 4000
MAX_KEYWORDS_CHARS = 2000
MAX_PARAMETERS_BYTES = 16 * 1024
MAX_SCHEMA_DEPTH = 8
MAX_RETRYABLE_ERRORS = 20
MAX_ERROR_CHARS = 64
MAX_WAIT_SECONDS = 20 * 60.0
"""Tope de lo que se espera a una llamada, declare lo que declare el dispositivo."""
DEFAULT_TIMEOUT_SECONDS = 30.0

TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_PROPERTY_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
"""Lo que aceptan los proveedores de LLM como nombre de parámetro."""
_TYPES = frozenset({"string", "number", "integer", "boolean", "array", "object", "null"})

RESERVED_ARGUMENTS = frozenset({"device", "owner", "question"})
"""Los argumentos que agrega el servidor: una declaración no puede usarlos."""


class InvalidDeclarationError(ValueError):
    """``str(exc)`` es la clase estable del motivo: viaja en la respuesta del anuncio."""


@dataclass(frozen=True)
class TimeoutArg:
    """El argumento cuyos segundos se suman a la espera (``default`` si la llamada no lo trae)."""

    name: str
    default: float = 0.0


@dataclass(frozen=True)
class ToolDeclaration:
    """La definición de una tool, escrita por el dispositivo que la ejecuta."""

    name: str
    description: str
    parameters: Mapping[str, Any]
    routing_keywords: str = ""
    result: Literal["json", "image"] = "json"
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    timeout_arg: TimeoutArg | None = None
    retryable_errors: frozenset[str] = frozenset()
    interruptible: bool = False
    """Si el dispositivo puede cortarla a mitad (``device.tool_cancel``)."""
    shareable: bool = False
    """Si un operador puede usarla en el dispositivo de otro usuario (``owner``)."""

    def wait(self, args: Mapping[str, Any]) -> float:
        """Cuánto se espera una llamada con estos argumentos."""
        seconds = self.timeout_seconds
        if self.timeout_arg is not None:
            asked = args.get(self.timeout_arg.name)
            # Un valor absurdo lo rechaza el dispositivo: acá solo no puede romper la espera.
            if (
                isinstance(asked, (int, float))
                and not isinstance(asked, bool)
                and 0 <= asked <= MAX_WAIT_SECONDS
            ):
                seconds += asked
            else:
                seconds += self.timeout_arg.default
        return min(seconds, MAX_WAIT_SECONDS)

    def same_for_the_agent(self, other: ToolDeclaration) -> bool:
        """Si el agente no notaría la diferencia entre las dos."""
        return self._visible() == other._visible()

    def _visible(self) -> tuple[object, ...]:
        return (
            self.name,
            self.description,
            dict(self.parameters),
            self.result,
            self.interruptible,
            self.shareable,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": dict(self.parameters),
            "routing_keywords": self.routing_keywords,
            "result": self.result,
            "timeout_seconds": self.timeout_seconds,
            "timeout_arg": (
                {"name": self.timeout_arg.name, "default": self.timeout_arg.default}
                if self.timeout_arg
                else None
            ),
            "retryable_errors": sorted(self.retryable_errors),
            "interruptible": self.interruptible,
            "shareable": self.shareable,
        }


@dataclass(frozen=True)
class AgentGrant:
    """Lo que un dispositivo otorga a un agente: las tools y si las comparte con los
    operadores."""

    tools: frozenset[str]
    shared: bool = False


@dataclass(frozen=True)
class Toolset:
    """Todo lo que anunció un dispositivo: una foto completa, que pisa la anterior."""

    platform: str
    tools: Mapping[str, ToolDeclaration] = field(default_factory=dict)
    grants: Mapping[str, AgentGrant] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "tools": [tool.to_json() for tool in self.tools.values()],
            "agents": {
                agent_id: {"tools": sorted(grant.tools), "shared_with_operators": grant.shared}
                for agent_id, grant in sorted(self.grants.items())
            },
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Toolset:
        """Lo guardado por ``to_json``. Lo que ya no pasa la validación se descarta."""
        tools, _ = parse_tools(data["tools"])
        return cls(
            platform=str(data["platform"]),
            tools=tools,
            grants={
                agent_id: AgentGrant(
                    frozenset(grant["tools"]) & tools.keys(), bool(grant["shared_with_operators"])
                )
                for agent_id, grant in data["agents"].items()
            },
        )


def parse_tools(
    raw: list[Any],
) -> tuple[dict[str, ToolDeclaration], list[dict[str, str | None]]]:
    """``(declaradas, ignoradas)``; cada ignorada es ``{name, reason}``."""
    accepted: dict[str, ToolDeclaration] = {}
    ignored: list[dict[str, str | None]] = []
    for item in raw:
        try:
            tool = parse_declaration(item)
            if tool.name in accepted:
                raise InvalidDeclarationError("duplicate_name")
            accepted[tool.name] = tool
        except InvalidDeclarationError as exc:
            name = item.get("name") if isinstance(item, dict) else None
            ignored.append(
                {
                    "name": encodable(name[:64]) if isinstance(name, str) else None,
                    "reason": str(exc),
                }
            )
    return accepted, ignored


def parse_declaration(raw: Any) -> ToolDeclaration:
    """Una tool declarada. Un campo que este servidor no conoce se ignora: una app más nueva
    puede mandarlo.

    Raises:
        InvalidDeclarationError: con la clase del motivo.
    """
    if not isinstance(raw, dict):
        raise InvalidDeclarationError("invalid_declaration")
    name = raw.get("name")
    if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
        raise InvalidDeclarationError("invalid_name")
    description = raw.get("description")
    if not _is_text(description, MAX_DESCRIPTION_CHARS) or not description.strip():
        raise InvalidDeclarationError("invalid_description")
    keywords = raw.get("routing_keywords") or ""
    if not _is_text(keywords, MAX_KEYWORDS_CHARS):
        raise InvalidDeclarationError("invalid_routing_keywords")
    parameters = _parameters(raw.get("parameters"))
    result = raw.get("result", "json")
    if result not in ("json", "image"):
        raise InvalidDeclarationError("invalid_result")
    timeout = raw.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if not _is_seconds(timeout) or timeout == 0:
        raise InvalidDeclarationError("invalid_timeout")
    errors = raw.get("retryable_errors") or []
    if (
        not isinstance(errors, list)
        or len(errors) > MAX_RETRYABLE_ERRORS
        or not all(_is_text(e, MAX_ERROR_CHARS) for e in errors)
    ):
        raise InvalidDeclarationError("invalid_retryable_errors")
    flags = {key: raw.get(key, False) for key in ("interruptible", "shareable")}
    if not all(isinstance(value, bool) for value in flags.values()):
        raise InvalidDeclarationError("invalid_flag")
    return ToolDeclaration(
        name=name,
        description=description,
        parameters=parameters,
        routing_keywords=keywords,
        result=result,
        timeout_seconds=min(float(timeout), MAX_WAIT_SECONDS),
        timeout_arg=_timeout_arg(raw.get("timeout_arg"), parameters),
        retryable_errors=frozenset(errors),
        **flags,
    )


def encodable(text: str) -> str:
    """``text`` tal como puede volver en una respuesta: un surrogate suelto sale como ``?``."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _is_text(value: Any, limit: int) -> TypeGuard[str]:
    """Texto dentro del tope y codificable: un surrogate suelto rompería la petición al LLM."""
    if not isinstance(value, str) or len(value) > limit:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_seconds(value: Any) -> bool:
    # El tope deja fuera ``inf`` y un entero que no cabe en un float; ``nan`` no compara.
    return type(value) in (int, float) and 0 <= value <= 1e9


def _timeout_arg(raw: Any, parameters: Mapping[str, Any]) -> TimeoutArg | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise InvalidDeclarationError("invalid_timeout_arg")
    name, default = raw.get("name"), raw.get("default", 0)
    if (
        not isinstance(name, str)
        or name not in parameters["properties"]
        or not _is_seconds(default)
    ):
        raise InvalidDeclarationError("invalid_timeout_arg")
    return TimeoutArg(name, min(float(default), MAX_WAIT_SECONDS))


def _parameters(raw: Any) -> dict[str, Any]:
    """El JSON Schema de los argumentos. Uno que el proveedor rechace tumbaría CADA turno del
    usuario, así que se revisa la forma y no solo el tamaño."""
    if not isinstance(raw, dict) or raw.get("type") != "object":
        raise InvalidDeclarationError("invalid_parameters")
    try:
        # ``allow_nan``: un NaN pasa el parser de Python y no es JSON para nadie más.
        text = json.dumps(raw, ensure_ascii=False, allow_nan=False)
        size = len(text.encode("utf-8"))
    except (ValueError, RecursionError):
        raise InvalidDeclarationError("invalid_parameters") from None
    if size > MAX_PARAMETERS_BYTES:
        raise InvalidDeclarationError("parameters_too_large")
    parameters = {**json.loads(text)}
    parameters.setdefault("properties", {})
    _check_schema(parameters, MAX_SCHEMA_DEPTH)
    # Los proveedores piden un objeto liso en la raíz.
    if parameters.keys() & {"anyOf", "oneOf", "allOf", "not", "enum"}:
        raise InvalidDeclarationError("invalid_parameters")
    if RESERVED_ARGUMENTS & parameters["properties"].keys():
        raise InvalidDeclarationError("reserved_argument")
    return parameters


def _check_schema(schema: Any, depth: int) -> None:
    def check(valid: bool) -> None:
        if not valid:
            raise InvalidDeclarationError("invalid_parameters")

    check(isinstance(schema, dict) and depth > 0)
    check("$ref" not in schema)
    kind = schema.get("type")
    kinds = kind if isinstance(kind, list) else [] if kind is None else [kind]
    check(all(isinstance(k, str) and k in _TYPES for k in kinds))
    check("type" not in schema or bool(kinds))
    if "properties" in schema:
        check(isinstance(schema["properties"], dict))
        for name, child in schema["properties"].items():
            check(_PROPERTY_NAME.fullmatch(name) is not None)
            _check_schema(child, depth - 1)
    if "required" in schema:
        required = schema["required"]
        check(isinstance(required, list) and all(isinstance(r, str) for r in required))
        check(set(required) <= schema.get("properties", {}).keys())
    check("array" not in kinds or "items" in schema)
    if "items" in schema:
        _check_schema(schema["items"], depth - 1)
    if "enum" in schema:
        check(isinstance(schema["enum"], list) and bool(schema["enum"]))
    if "description" in schema:
        check(isinstance(schema["description"], str))
    extra = schema.get("additionalProperties", True)
    if not isinstance(extra, bool):
        _check_schema(extra, depth - 1)
    if "not" in schema:
        _check_schema(schema["not"], depth - 1)
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            check(isinstance(schema[key], list) and bool(schema[key]))
            for option in schema[key]:
                _check_schema(option, depth - 1)
