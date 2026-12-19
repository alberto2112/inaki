"""Tool ``backup``: the operator's exports, from a conversation or ``inaki tool backup``.

One capability, three surfaces (CLAUDE.md, "canal THIN"): the logic is the composition
root's ``BackupService``; this tool and the admin endpoints only translate to it. The
whole tool is operator-only: the catalog names every agent and user folder, and an
export copies all of the instance's history.

A password NEVER goes through here: the tool has no such parameter and refuses any
argument it does not declare, so the sensitive tier (credentials encrypted with a
password) is only reachable from the CLI and ``POST /admin/backup/exports``. What the
LLM sees ends up in ``history.db``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Protocol

from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.errors import BackupError

_OPERATIONS = ["catalog", "export", "status", "cancel"]
_NAME_LIST = {"type": "array", "items": {"type": "string"}}
_SELECTION_KEYS = (
    "agents",
    "sub_agents",
    "config",
    "databases",
    "workspace",
    "extensions",
    "include_caches",
)


class BackupOperations(Protocol):
    """What the tool needs from the composition root's ``BackupService``."""

    async def catalog(self) -> dict[str, object]: ...

    async def export(self, fields: Mapping[str, object]) -> dict[str, object]: ...

    def status(self, job_id: str | None = None) -> dict[str, object]: ...

    def cancel(self, job_id: str) -> dict[str, object]: ...


class BackupTool(ITool):
    name = "backup"
    description = (
        "Back up this Inaki instance to a ZIP on the server (operator only). Operations: "
        "'catalog' (what can be exported: agents, sub-agents, databases, extensions, "
        "workspaces, sizes and suggested dependencies), 'export' (starts a background "
        "export and returns its job id at once; optional selection: 'agents', "
        "'sub_agents', 'databases', 'extensions' as lists of names — omitted means all, "
        "empty means none —, 'config', 'workspace' ('all', 'referenced', 'none'), "
        "'include_caches'), 'status' (one job with 'job_id', or the list), 'cancel' "
        "('job_id'). Credentials never travel through this tool: an encrypted copy of "
        "them is only made from the CLI or the admin web. The ZIP stays on the server "
        "until it expires; report its path, size and expiry, never its contents."
    )
    routing_keywords = (
        "backup copia de seguridad exportar respaldo guardar datos del agente descargar zip "
        "hacé un backup exportá la instancia estado de la exportación cancelar backup "
        "backup export instance archive download zip status cancel "
        "sauvegarde exporter archive télécharger zip"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "operation": {"type": "string", "enum": _OPERATIONS},
            "job_id": {"type": "string", "description": "'status' / 'cancel': the job id."},
            "agents": {**_NAME_LIST, "description": "Main agents to export."},
            "sub_agents": {**_NAME_LIST, "description": "Sub-agents to export."},
            "databases": {**_NAME_LIST, "description": "Database kinds to export."},
            "extensions": {**_NAME_LIST, "description": "Shared extensions to export."},
            "config": {"type": "boolean", "description": "Include global.yaml (default true)."},
            "workspace": {"type": "string", "enum": ["all", "referenced", "none"]},
            "include_caches": {
                "type": "boolean",
                "description": "Include rebuildable caches (default false).",
            },
        },
        "required": ["operation"],
    }
    requires_operator = True
    operation_param = "operation"
    trace_operations = frozenset({"export", "cancel"})

    def __init__(self, service: BackupOperations) -> None:
        self._service = service

    async def execute(self, **kwargs: Any) -> ToolResult:
        unknown = sorted(set(kwargs) - set(self.parameters_schema["properties"]))
        if unknown:
            # A ``password`` (or anything else) the LLM invents is refused, not dropped:
            # dropping it in silence would make it think the copy is encrypted.
            return self._fail(
                f"Parámetro desconocido: {', '.join(unknown)}. Las credenciales solo se "
                "exportan desde el CLI o la web de administración.",
            )
        operation = self.operation_of(kwargs)
        try:
            if operation == "catalog":
                return self._ok(await self._service.catalog())
            if operation == "export":
                fields = {key: kwargs[key] for key in _SELECTION_KEYS if key in kwargs}
                return self._ok(await self._service.export(fields))
            if operation == "status":
                job_id = kwargs.get("job_id")
                return self._ok(self._service.status(str(job_id) if job_id else None))
            if operation == "cancel":
                job_id = str(kwargs.get("job_id") or "").strip()
                if not job_id:
                    return self._fail("'job_id' es requerido.")
                return self._ok(self._service.cancel(job_id))
            return self._fail(f"Operación desconocida: {operation!r}.")
        except BackupError as exc:
            return self._fail(str(exc))

    def _ok(self, payload: object) -> ToolResult:
        return ToolResult(
            tool_name=self.name, output=json.dumps(payload, ensure_ascii=False), success=True
        )

    def _fail(self, message: str) -> ToolResult:
        return ToolResult(
            tool_name=self.name,
            output=json.dumps({"success": False, "error": message}, ensure_ascii=False),
            success=False,
            error=message,
            retryable=False,
        )
