"""Tool ``backup``: the operator's exports, from a conversation or ``inaki tool backup``.

One capability, three surfaces (CLAUDE.md, "canal THIN"): the logic is the composition
root's ``BackupService``; this tool and the admin endpoints only translate to it. The
whole tool is operator-only: the catalog names every agent and user folder, and an
export copies all of the instance's history.

A password NEVER goes through here: the tool has no such parameter and refuses any
argument it does not declare, so the sensitive tier (credentials encrypted with a
password) is only reachable from the CLI and ``POST /admin/backup/exports``. What the
LLM sees ends up in ``history.db``.

Delivery (``export`` with ``send``, and the ``send`` operation) hands the ZIP to the
conversation that asked for it, inside the SAME call: the tool waits a bounded time for
the job and sends through the channel's outbound. Nothing is pushed later from outside
the turn, so the history keeps a single writer (``outbound-send-single-owner``). The
sender comes from the composition root (the shared ``FileDelivery`` core): this module
cannot import the tools module.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.errors import BackupError

_OPERATIONS = ["catalog", "export", "status", "cancel", "send"]
_ACTIVE = frozenset({"queued", "running"})
_WAIT_SECONDS = 60.0
_POLL_SECONDS = 0.5
_WHERE = (
    "La copia sigue en el servidor: descargala desde la web de administración (/admin/backup/ui)."
)
_NAME_LIST = {"type": "array", "items": {"type": "string"}}
_NAME_LIST_OR_NEEDED = {"anyOf": [_NAME_LIST, {"type": "string", "enum": ["needed"]}]}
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

    def download(self, job_id: str) -> Path | None: ...


class FileSender(Protocol):
    """Delivers a file to the conversation of the current call (the channel's outbound)."""

    def check(self) -> str | None:
        """Why this call cannot receive a file (no conversation, ephemeral…), or ``None``."""
        ...

    async def send(self, path: Path, caption: str) -> str | None:
        """Sends ``path``; ``None`` when it went out, else why nothing was sent."""
        ...


class BackupTool(ITool):
    name = "backup"
    description = (
        "Back up this Inaki instance to a ZIP on the server (operator only). Operations: "
        "'catalog' (what can be exported: agents, sub-agents, databases, extensions, "
        "workspaces, sizes and suggested dependencies), 'export' (starts a background "
        "export and returns its job id at once; optional selection: 'agents', "
        "'sub_agents', 'databases', 'extensions' as lists of names — omitted means all, "
        "empty means none; 'sub_agents' and 'extensions' also take 'needed' —, 'config', 'workspace' ('all', 'referenced', 'none'), "
        "'include_caches'; 'send': true waits for it and delivers the ZIP to this "
        "conversation), 'status' (one job with 'job_id', or the list), 'cancel' "
        "('job_id'), 'send' (deliver a finished job's ZIP to this conversation, "
        "'job_id'). A delivery waits up to a minute; if the export is still running "
        "the result says so, and 'send' with its job id delivers it later. Files above "
        "the channel's size limit cannot be sent: they are downloaded from the admin web. "
        "Credentials never travel through this tool: an encrypted copy of them is only "
        "made from the CLI or the admin web. Report a ZIP's path, size and expiry, never "
        "its contents."
    )
    routing_keywords = (
        "backup copia de seguridad exportar respaldo guardar datos del agente descargar zip "
        "hacé un backup exportá la instancia estado de la exportación cancelar backup "
        "mandame la copia de seguridad envíame el backup pásame el zip del agente "
        "backup export instance archive download zip status cancel send me the backup "
        "sauvegarde exporter archive télécharger zip envoie-moi la sauvegarde"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "operation": {"type": "string", "enum": _OPERATIONS},
            "job_id": {
                "type": "string",
                "description": "'status' / 'cancel' / 'send': the job id.",
            },
            "agents": {**_NAME_LIST, "description": "Main agents to export."},
            "sub_agents": {
                **_NAME_LIST_OR_NEEDED,
                "description": "Sub-agents to export, or 'needed': the ones the chosen agents use.",
            },
            "databases": {**_NAME_LIST, "description": "Database kinds to export."},
            "extensions": {
                **_NAME_LIST_OR_NEEDED,
                "description": (
                    "Shared extensions to export, or 'needed': the ones whose tools the "
                    "chosen agents use."
                ),
            },
            "config": {"type": "boolean", "description": "Include global.yaml (default true)."},
            "workspace": {"type": "string", "enum": ["all", "referenced", "none"]},
            "include_caches": {
                "type": "boolean",
                "description": "Include rebuildable caches (default false).",
            },
            "send": {
                "type": "boolean",
                "description": "'export': wait for it and deliver the ZIP to this conversation.",
            },
        },
        "required": ["operation"],
    }
    requires_operator = True
    operation_param = "operation"
    trace_operations = frozenset({"export", "cancel", "send"})

    def __init__(
        self,
        service: BackupOperations,
        sender: FileSender | None = None,
        *,
        wait_seconds: float = _WAIT_SECONDS,
        poll_seconds: float = _POLL_SECONDS,
    ) -> None:
        self._service = service
        self._sender = sender
        self._wait_seconds = wait_seconds
        self._poll_seconds = poll_seconds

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
                if not isinstance(kwargs.get("send", False), bool):
                    # Not dropped: a copy made but never delivered would look like a bug.
                    return self._fail("'send' debe ser true o false.")
                if kwargs.get("send") is not True:
                    return self._ok(await self._service.export(fields))
                # Checked before the job exists: a copy nobody can receive is not made.
                refused = self._cannot_deliver()
                if refused:
                    return self._fail(refused)
                job = await self._service.export(fields)
                return await self._deliver(str(job["id"]))
            if operation == "send":
                job_id = str(kwargs.get("job_id") or "").strip()
                if not job_id:
                    return self._fail("'job_id' es requerido.")
                refused = self._cannot_deliver()
                if refused:
                    return self._fail(refused)
                return await self._deliver(job_id)
            if operation == "status":
                wanted = kwargs.get("job_id")
                return self._ok(self._service.status(str(wanted) if wanted else None))
            if operation == "cancel":
                job_id = str(kwargs.get("job_id") or "").strip()
                if not job_id:
                    return self._fail("'job_id' es requerido.")
                return self._ok(self._service.cancel(job_id))
            return self._fail(f"Operación desconocida: {operation!r}.")
        except BackupError as exc:
            return self._fail(str(exc))

    def _cannot_deliver(self) -> str | None:
        if self._sender is None:
            return (
                "Esta conversación no puede recibir ficheros: no hay canal por el que "
                "entregar la copia. " + _WHERE
            )
        return self._sender.check()

    async def _deliver(self, job_id: str) -> ToolResult:
        """Waits (bounded) for the job and sends its ZIP; a job still running is data."""
        assert self._sender is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._wait_seconds
        job = self._service.status(job_id)
        while job.get("state") in _ACTIVE and loop.time() < deadline:
            await asyncio.sleep(self._poll_seconds)
            job = self._service.status(job_id)
        if job.get("state") in _ACTIVE:
            return self._ok(
                {
                    **job,
                    "sent": False,
                    "note": (
                        f"La exportación {job_id} sigue en curso. Cuando termine, pedí "
                        f"'send' con job_id={job_id} para recibirla aquí."
                    ),
                }
            )
        path = self._service.download(job_id) if job.get("available") else None
        if path is None:
            reason = job.get("error") or job.get("note") or f"estado {job.get('state')}"
            return self._fail(f"La exportación {job_id} no se puede enviar: {reason}")
        caption = f"Copia de seguridad {job_id} ({job.get('size_human', '?')})."
        problem = await self._sender.send(path, caption)
        if problem:
            return self._fail(f"{problem} {_WHERE}")
        return self._ok({**job, "sent": True})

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
