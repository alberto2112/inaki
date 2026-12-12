"""ConfigTool — el agente consulta su propia configuración y, a pedido del operador, la cambia.

Responde "¿con qué parámetros estoy corriendo?" sobre el snapshot que el
proceso tiene CARGADO, no sobre los YAML. La diferencia importa: entre lo
escrito y lo cargado hay un reinicio de por medio, y además el schema coerce
valores al validar. Un agente que leyera los ficheros contestaría con
seguridad algo que no es lo que está ejecutando.

Es UNA tool con privilegio POR OPERACIÓN: ``get`` y ``list`` (lectura) corren en
cualquier turno; ``set`` solo en un turno del operador (``requires_operator``,
``unlocked_operations={"get", "list"}``; el kernel lo hace cumplir en ``run_tool_loop``).
Antes eran dos tools (``config`` y ``config_set``); un historial viejo puede mencionar
``config_set``. En el resto del código ``config set`` abrevia la operación ``set`` de esta tool.

``set`` solo existe cuando hay de dónde aplicarlo (daemon + agente regular, con el store
de overrides y el reloader): sin ``escritura`` la tool se construye SOLO lectura (enum
``get``/``list``, no privilegiada). Por eso el schema, la descripción y el privilegio son
atributos de INSTANCIA fijados en ``__init__``; ``ToolRegistry.register`` los valida igual.

MUTAR un parámetro en caliente no existe como concepto en este sistema: los providers y los
use cases reciben sus valores al construirse (``ResolvedLLMConfig``, los Settings VO
``frozen=True``), así que mutar el objeto de config no cambiaría el comportamiento de la
siguiente llamada — solo haría que la tool y el runtime discrepen. Lo que sí existe es
CAMBIAR la config reconstruyendo el daemon: ``set`` delega en ``ManageOverridesUseCase``,
que valida el cambio con el loader del arranque, lo guarda en la capa de overrides EN
MEMORIA y pide el reload que lo aplica. Los valores pisados así llevan el origen
``runtime`` y se pierden en un ``/reload`` manual o un reinicio. Persistir un cambio es
escribir la capa YAML y recargar el daemon (``inaki reload``). La tool NO decide su
privilegio: lee el ``ChannelContext`` solo para saber a qué chat avisar cuando el daemon
vuelva, nunca para autorizarse (la delegación sync corre dentro del turno del padre y
heredaría ese contexto).

Las credenciales NO salen de acá con ningún parámetro: el snapshot que recibe
esta tool ya viene redactado desde ``RuntimeConfigUseCase``. De un secreto se
puede saber si está puesto o si falta, nunca su valor.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from inaki.config.use_cases.runtime_config import (
    ORIGIN_RUNTIME,
    RuntimeField,
    RuntimeConfigUseCase,
)
from inaki.config.use_cases.runtime_overrides import (
    SetStatus,
    ManageOverridesUseCase,
    RejectionReason,
    SetResult,
)
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.channel_context import ChannelContext

_MAX_FIELDS = 120
"""Techo de campos por ``list``. La config entera son ~90 campos y las
extensiones la agrandan; volcarla completa en cada consulta se come el
presupuesto de tokens del turno para responder una pregunta puntual."""


_REJECTED = "Rejected, nothing was changed: "

_RESTART = (
    "It applies when the daemon restarts right after this reply{confirmation}. "
    "The restart also loads any edit made to the config files since the last start. "
    "Kept in memory only: a manual /reload, a service restart or a failed restart "
    "discards it."
)

_READ_OPERATIONS = ("get", "list")
_WRITE_OPERATION = "set"


@dataclass(frozen=True)
class ConfigWrite:
    """Lo que necesita la operación ``set``: de dónde aplicarla y a quién avisar."""

    uc: ManageOverridesUseCase
    get_channel_context: Callable[[], ChannelContext | None]
    has_outbound: Callable[[str], bool]


_DESCRIPTION_READ = (
    "Read the agent's own live configuration: the parameters currently loaded "
    "in memory, not what is written in the config files. "
    "Required parameter: 'operation', one of: "
    "'get' (read one parameter; needs 'path'), "
    "'list' (show the parameters under a section; optional 'prefix'). "
    "Paths are dotted, e.g. 'llm.model', 'llm.temperature', 'memories.db_filename', "
    "'tools.semantic_routing_top_k'. There is no 'global.' or 'agent.' prefix: "
    "those are the config LAYER a value comes from, which is reported as its origin. "
    "Use 'list' without a prefix to discover the top-level sections. "
)

_DESCRIPTION_READ_ONLY = (
    _DESCRIPTION_READ
    + "This tool is read-only. Values marked [runtime] were changed at runtime and are "
    "lost on a manual reload or a restart. "
)

_DESCRIPTION_WITH_WRITE = (
    _DESCRIPTION_READ + "Reading ('get', 'list') is open to everyone. "
    "'set' CHANGES one of your own parameters at runtime (needs 'path' and 'value'): it is "
    "Operator only, it runs only when the turn comes from the operator (for example, the "
    "operator in a private chat); otherwise it is refused. "
    "The change is validated first and kept in memory only (never written to the config "
    "files). It takes effect when the daemon restarts, which happens automatically right "
    "after this reply; a manual /reload, a service restart or a failed restart discards ALL "
    "runtime changes (a manual /reload is the way to undo them). To undo a single change, "
    "set the value you want. Credentials, the system prompt, workspace containment, the "
    "embedding settings, file paths and databases, channels, providers and the admin server "
    "cannot be changed with 'set'. Read the current value first: values changed with 'set' "
    "show the origin [runtime]. "
)

_DESCRIPTION_CREDENTIALS = (
    "Credentials (API keys, tokens, passwords) are always redacted: you can report "
    "whether one is set or missing, never its value."
)

# Disparadores multilingües SOLO para el embedding del semantic routing
# (no van al schema del LLM). Cómo un humano pregunta por la config.
_KEYWORDS_READ = (
    "qué modelo estás usando, con qué configuración corrés, cuál es tu temperatura, "
    "qué parámetros tenés cargados, mostrame tu configuración, cómo estás configurado, "
    "qué proveedor de llm usás, tenés la api key puesta, qué credenciales te faltan, "
    "de qué fichero sale ese valor, cuál es tu zona horaria, qué base de datos usás. "
    "what model are you using, what is your configuration, show me your settings, "
    "what temperature do you run with, which llm provider are you using, "
    "do you have the api key configured, what parameters are loaded, "
    "where does that value come from, what is your timezone. "
    "quel modèle utilises-tu, quelle est ta configuration, montre-moi tes paramètres, "
    "quel fournisseur llm utilises-tu, as-tu la clé api configurée."
)

_KEYWORDS_WRITE = (
    " cambiá tu modelo a, usá otro modelo, poné la temperatura en, bajá la temperatura, "
    "subí el límite de tokens, cambiá la configuración, desactivá la consolidación de "
    "memoria, cambiá tu zona horaria. "
    "change your model to, switch to another model, set the temperature to, "
    "change your configuration, disable memory consolidation, change your timezone. "
    "change de modèle, mets la température à, modifie ta configuration."
)

_SCHEMA_BASE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "operation": {
            "type": "string",
            "enum": list(_READ_OPERATIONS),
            "description": "The action to perform.",
        },
        "path": {
            "type": "string",
            "description": (
                "Dotted path of the parameter ('get' and 'set' require it). Example: 'llm.model'."
            ),
        },
        "prefix": {
            "type": "string",
            "description": (
                "With 'list': restrict to the parameters under this section. "
                "Example: 'llm' or 'memories.consolidation'. Omit to list everything."
            ),
        },
    },
    "required": ["operation"],
}

_PROPERTY_VALUE: dict[str, Any] = {
    "type": ["string", "number", "integer", "boolean", "array", "object", "null"],
    "description": (
        "With 'set': the new value. A map changes only the keys you give; a list replaces "
        "the whole list; null disables the parameter or section."
    ),
}


class ConfigTool(ITool):
    name = "config"
    operation_param = "operation"

    def __init__(
        self,
        runtime_config: RuntimeConfigUseCase,
        *,
        write: ConfigWrite | None = None,
    ) -> None:
        self._uc = runtime_config
        self._write = write
        # Atributos de INSTANCIA: con o sin `set` la tool es otra (schema, privilegio).
        schema = copy.deepcopy(_SCHEMA_BASE)
        if write is None:
            self.description = _DESCRIPTION_READ_ONLY + _DESCRIPTION_CREDENTIALS
            self.routing_keywords = _KEYWORDS_READ
        else:
            schema["properties"]["operation"]["enum"].append(_WRITE_OPERATION)
            schema["properties"]["value"] = copy.deepcopy(_PROPERTY_VALUE)
            self.description = _DESCRIPTION_WITH_WRITE + _DESCRIPTION_CREDENTIALS
            self.routing_keywords = _KEYWORDS_READ + _KEYWORDS_WRITE
            self.requires_operator = True
            self.unlocked_operations = frozenset(_READ_OPERATIONS)
        self.parameters_schema = schema

    def _fail(self, message: str) -> ToolResult:
        # Consultar config no tiene fallos transitorios: el snapshot está en
        # memoria. Un reintento devolvería exactamente lo mismo.
        return ToolResult(
            tool_name=self.name,
            output=message,
            success=False,
            error=message,
            retryable=False,
        )

    @staticmethod
    def _format_value(field: RuntimeField) -> str:
        return f"{field.path} = {field.value!r}  [{field.source}]"

    async def execute(self, **kwargs: Any) -> ToolResult:
        # Despacho y autorización salen de la MISMA función (`operation_of`).
        operation = self.operation_of(kwargs)

        if operation is None:
            return self._fail("The 'operation' parameter is required.")
        if operation == "get":
            return self._get(str(kwargs.get("path") or "").strip())
        if operation == "list":
            return self._list(str(kwargs.get("prefix") or "").strip())
        if operation == _WRITE_OPERATION and self._write is not None:
            return self._set(kwargs)
        valid = "Use 'get', 'list' or 'set'." if self._write is not None else "Use 'get' or 'list'."
        return self._fail(f"Unknown operation '{operation}'. {valid}")

    def _get(self, path: str) -> ToolResult:
        if not path:
            return self._fail("'path' is required for operation 'get'.")

        field = self._uc.get(path)
        if field is None:
            # Decir "no existe" a secas empuja al modelo a inventar el valor que
            # no encontró. Nombrar los paths vecinos le da el siguiente paso.
            suggestions = self._uc.suggestions(path)
            hint = (
                f" Did you mean one of: {', '.join(suggestions)}?"
                if suggestions
                else " Use operation 'list' to see the available sections."
            )
            return self._fail(f"No configuration parameter at '{path}'.{hint}")

        lines = [self._format_value(field)]
        if field.source == ORIGIN_RUNTIME:
            lines.append(
                "This value was changed at runtime with operation 'set'. It is kept in memory "
                "only: a manual /reload, a service restart or a failed restart discards it."
            )
        if field.is_secret:
            lines.append(
                "This is a credential: its value is never exposed. Report only whether it is set."
            )
        return ToolResult(tool_name=self.name, output="\n".join(lines), success=True)

    def _list(self, prefix: str) -> ToolResult:
        fields = self._uc.list_items(prefix or None)
        if not fields:
            suggestions = self._uc.suggestions(prefix)
            hint = f" Did you mean one of: {', '.join(suggestions)}?" if suggestions else ""
            return self._fail(f"No configuration parameters under '{prefix}'.{hint}")

        title = (
            f"{len(fields)} parameter(s) under '{prefix}'"
            if prefix
            else f"{len(fields)} parameter(s) loaded"
        )
        lines = [f"{title} (value [origin: which config layer set it]):"]
        lines += [self._format_value(c) for c in fields[:_MAX_FIELDS]]
        if len(fields) > _MAX_FIELDS:
            lines.append(f"... {len(fields) - _MAX_FIELDS} more. Narrow the search with 'prefix'.")
        return ToolResult(tool_name=self.name, output="\n".join(lines), success=True)

    def _set(self, kwargs: dict[str, Any]) -> ToolResult:
        assert self._write is not None  # lo garantiza `execute`
        path = str(kwargs.get("path") or "").strip()
        if not path:
            return self._fail("'path' is required.")
        if "value" not in kwargs:
            # `null` es un valor (desactiva); la ausencia es un error del LLM.
            return self._fail("'value' is required (use null to disable).")

        warning_for = self._chat_to_warn()
        result = self._write.uc.set(path, kwargs["value"], warning_for=warning_for)
        return self._translate(result, will_warn=warning_for is not None)

    def _chat_to_warn(self) -> tuple[str, str] | None:
        """``(canal, chat_id)`` del turno, solo si ese canal puede mandar el aviso después.

        REST/CLI ya vieron el output de la tool; sin contexto (invocación admin) no hay a quién.
        """
        assert self._write is not None
        context = self._write.get_channel_context()
        if context is None or not self._write.has_outbound(context.channel_type):
            return None
        return context.channel_type, context.context_id

    def _translate(self, r: SetResult, *, will_warn: bool) -> ToolResult:
        if r.status is SetStatus.ACCEPTED:
            confirmation = "; you will get a confirmation here when it is back" if will_warn else ""
            output = f"Accepted: {r.path} = {r.value!r} (was {r.previous!r}). " + _RESTART.format(
                confirmation=confirmation
            )
            return ToolResult(tool_name=self.name, output=output, success=True)
        if r.status is SetStatus.NO_CHANGE:
            return ToolResult(
                tool_name=self.name,
                output=f"{r.path} is already {r.value!r}. Nothing to change.",
                success=True,
            )
        return self._fail(self._reason(r))

    @staticmethod
    def _reason(r: SetResult) -> str:
        reason = r.reason
        if reason is RejectionReason.RELOAD_MANUAL:
            return (
                "A manual reload is in progress and runtime changes are being discarded. "
                "Try again after the restart."
            )
        if reason is RejectionReason.FIXED_PATH:
            return (
                f"'{r.path}' cannot be changed at runtime: it is a protected setting "
                "(credentials, file paths and databases, the system prompt, workspace "
                "containment, embedding, channels, providers or the admin server). "
                "Edit the config files and restart instead."
            )
        if reason is RejectionReason.UNKNOWN_PATH:
            hint = (
                f" Did you mean one of: {', '.join(r.suggestions)}?"
                if r.suggestions
                else " Use the 'config' tool (operation 'list') to see the available sections."
            )
            return f"No configuration parameter at '{r.path}'.{hint}"
        if reason is RejectionReason.INVALID_CONFIG:
            return f"{_REJECTED}the configuration would not load with this change. {r.detail}"
        if reason is RejectionReason.CONSTRUCTION_REJECTED:
            return f"{_REJECTED}{r.detail}"
        if reason is RejectionReason.BROKEN_DISK:
            return (
                f"{_REJECTED}the config files on disk do not load right now "
                f"(were they edited without a reload?). {r.detail}"
            )
        return f"{_REJECTED}{r.detail}"
