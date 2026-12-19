"""The daemon's backup capability: catalog, export jobs, status, cancel, download.

ONE implementation behind every surface (CLAUDE.md, "canal THIN"): the ``backup`` tool
(and through it ``POST /admin/tool/invoke`` / ``inaki tool backup``) and the admin
endpoints for binaries (``inaki/channels/rest/routers/backup.py``) all call this.

The service is rebuilt by every assembly (it holds THAT iteration's config and registry);
the jobs it submits to are the process's (``BackupJobs``, created once by
``run_daemon_mode``), so a ``/reload`` never stops an export. A plan is built when the
job is submitted, against the config in force then.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path

from inaki.app.backup_catalog import build_catalog
from inaki.app.backup_plan import build_export_plan
from inaki.backup.jobs import BackupJob, BackupJobs
from inaki.backup.selection import selection_from_fields
from inaki.backup.vault import validate_password
from inaki.config import AgentRegistry, GlobalConfig
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.shared.errors import BackupError
from inaki.tools.builtin.file_delivery import DeliveryFailure, FileDelivery

DOWNLOAD_PATH = "/admin/backup/exports/{job_id}/download"
NEEDED = "needed"
"""``sub_agents`` / ``extensions`` value: the ones the chosen agents use (the catalog's
suggestions), resolved here so a client without the catalog can ask for them."""
_NEEDED_CATEGORY = {"sub_agents": "sub_agent", "extensions": "extension"}


class ChannelFileSender:
    """The ``backup`` tool's sender: the ZIP goes out through the SAME delivery core as
    ``send_file`` and ``send_artifact`` (destination from the call's channel context, the
    channel's size limit, the single owner of the history row). The tool's module cannot
    import the tools module, so the composition root adapts it here."""

    _TOOL = "backup"
    _LABEL = "file"

    def __init__(self, delivery: FileDelivery) -> None:
        self._delivery = delivery

    def check(self) -> str | None:
        target = self._delivery.open(self._TOOL, OutboundKind.FILE, self._LABEL)
        return target.message if isinstance(target, DeliveryFailure) else None

    async def send(self, path: Path, caption: str) -> str | None:
        target = self._delivery.open(self._TOOL, OutboundKind.FILE, self._LABEL)
        if isinstance(target, DeliveryFailure):
            return target.message
        failure = await self._delivery.send(
            target,
            tool_name=self._TOOL,
            kind=OutboundKind.FILE,
            label=self._LABEL,
            paths=[path],
            caption=caption,
        )
        return failure.message if failure is not None else None


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"  # unreachable: the loop always returns


class BackupService:
    """Args:
    jobs: The process's export jobs.
    home: The instance home.
    global_cfg / registry: This assembly's config (the same inputs as the CLI).
    tool_owner: ``tool name -> shared extension`` of the tools actually registered,
        for the catalog's "this agent uses a tool of extension X" suggestions.
    retention_days: ``backup.retention_days``: a job's ZIP expires that many days after
        it was made, and the next export deletes it (0: never).
    """

    def __init__(
        self,
        jobs: BackupJobs,
        *,
        home: Path,
        global_cfg: GlobalConfig,
        registry: AgentRegistry,
        tool_owner: Mapping[str, str],
        retention_days: int,
    ) -> None:
        self._jobs = jobs
        self._home = home
        self._global_cfg = global_cfg
        self._registry = registry
        self._tool_owner = tool_owner
        self._retention_days = retention_days

    async def catalog(self) -> dict[str, object]:
        catalog = await asyncio.to_thread(
            build_catalog,
            self._home,
            self._global_cfg,
            self._registry,
            tool_owner=self._tool_owner,
        )
        return {**catalog.to_dict(), "retention_days": self._retention_days}

    async def export(
        self, fields: Mapping[str, object], *, password: str | None = None
    ) -> dict[str, object]:
        """Validates ``fields`` and submits the job; returns it, still queued.

        ``password`` (only the admin endpoint passes one) turns the sensitive tier on.
        Every error is a ``BackupError`` with a message for the operator.
        """
        if password is not None:
            validate_password(password)
        fields = await self._resolve_needed(fields)
        selection = selection_from_fields(fields, sensitive=password is not None)
        plan = await asyncio.to_thread(
            build_export_plan,
            self._home,
            self._global_cfg,
            self._registry,
            include_caches=selection.caches,
            selection=selection,
        )
        job = self._jobs.submit(plan, password=password, retention_days=self._retention_days)
        return self.describe(job)

    async def _resolve_needed(self, fields: Mapping[str, object]) -> Mapping[str, object]:
        """Replaces ``"needed"`` with the names the chosen agents' suggestions give: the
        same rule the catalog shows (delegation targets, memory jobs, extensions of their
        tools), so the web's presets and a client without the catalog agree."""
        asked = [key for key in _NEEDED_CATEGORY if fields.get(key) == NEEDED]
        if not asked:
            return fields
        catalog = await asyncio.to_thread(
            build_catalog,
            self._home,
            self._global_cfg,
            self._registry,
            tool_owner=self._tool_owner,
        )
        chosen = fields.get("agents")
        wanted = set(chosen) if isinstance(chosen, list) else None
        resolved = dict(fields)
        for key in asked:
            category = _NEEDED_CATEGORY[key]
            resolved[key] = sorted(
                {
                    suggestion.id
                    for agent in catalog.agents
                    if wanted is None or agent.id in wanted
                    for suggestion in agent.suggests
                    if suggestion.category == category
                }
            )
        return resolved

    def status(self, job_id: str | None = None) -> dict[str, object]:
        if job_id is None:
            return {"jobs": [self.describe(job) for job in self._jobs.all_jobs()]}
        job = self._jobs.get(job_id)
        if job is None:
            raise BackupError(f"No existe la exportación {job_id}.")
        return self.describe(job)

    def cancel(self, job_id: str) -> dict[str, object]:
        return self.describe(self._jobs.cancel(job_id))

    def download(self, job_id: str) -> Path | None:
        """The ZIP of a finished, unexpired job; ``None`` for anything else."""
        return self._jobs.file_of(job_id)

    def describe(self, job: BackupJob) -> dict[str, object]:
        """The job as the tool and the web show it: its record plus availability."""
        available = job.state == "done" and self._jobs.file_of(job.id) is not None
        data = job.to_dict()
        data["available"] = available
        if job.size is not None:
            data["size_human"] = _human(job.size)
        if available:
            data["download"] = DOWNLOAD_PATH.format(job_id=job.id)
        elif job.state == "done":
            data["note"] = "El ZIP ya no está en el servidor (caducó o se borró)."
        return data
