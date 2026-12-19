"""Tool ``backup``: translates to the service and never lets a password through."""

from __future__ import annotations

import json
from collections.abc import Mapping

from inaki.backup.tools.backup_tool import BackupTool
from inaki.shared.errors import BackupError, BackupInProgressError
from inaki.tools.registry import ToolRegistry


class FakeService:
    def __init__(self) -> None:
        self.exported: list[dict[str, object]] = []
        self.cancelled: list[str] = []

    async def catalog(self) -> dict[str, object]:
        return {"agents": [{"id": "bot"}]}

    async def export(self, fields: Mapping[str, object]) -> dict[str, object]:
        if fields.get("agents") == ["ghost"]:
            raise BackupError("Agente inexistente: ghost.")
        if fields.get("agents") == ["busy"]:
            raise BackupInProgressError("Ya hay una exportación en curso (bk-1).")
        self.exported.append(dict(fields))
        return {"id": "bk-000000000001", "state": "queued"}

    def status(self, job_id: str | None = None) -> dict[str, object]:
        return {"jobs": []} if job_id is None else {"id": job_id, "state": "done"}

    def cancel(self, job_id: str) -> dict[str, object]:
        self.cancelled.append(job_id)
        return {"id": job_id, "state": "running"}


def _tool() -> tuple[BackupTool, FakeService]:
    service = FakeService()
    return BackupTool(service), service


async def test_export_passes_only_the_selection_and_returns_the_job_at_once() -> None:
    tool, service = _tool()
    result = await tool.execute(
        operation="export", agents=["bot"], databases=[], workspace="none", include_caches=True
    )
    assert result.success
    assert json.loads(result.output)["state"] == "queued"
    assert service.exported == [
        {"agents": ["bot"], "databases": [], "workspace": "none", "include_caches": True}
    ]


async def test_a_password_or_any_undeclared_argument_is_refused_not_dropped() -> None:
    tool, service = _tool()
    result = await tool.execute(operation="export", password="hunter2hunter2")
    assert not result.success
    assert "password" in (result.error or "")
    assert "hunter2" not in result.output
    assert service.exported == []
    assert "password" not in tool.parameters_schema["properties"]


async def test_catalog_status_and_cancel() -> None:
    tool, service = _tool()
    assert json.loads((await tool.execute(operation="catalog")).output)["agents"][0]["id"] == "bot"
    assert json.loads((await tool.execute(operation="status")).output) == {"jobs": []}
    one = await tool.execute(operation="status", job_id="bk-000000000001")
    assert json.loads(one.output)["id"] == "bk-000000000001"
    assert (await tool.execute(operation="cancel", job_id="bk-000000000001")).success
    assert service.cancelled == ["bk-000000000001"]
    missing = await tool.execute(operation="cancel")
    assert not missing.success and "job_id" in (missing.error or "")


async def test_service_errors_are_tool_failures() -> None:
    tool, _ = _tool()
    for agents in (["ghost"], ["busy"]):
        result = await tool.execute(operation="export", agents=agents)
        assert not result.success and result.retryable is False
        assert json.loads(result.output)["success"] is False
    unknown = await tool.execute(operation="restore")
    assert not unknown.success and "desconocida" in (unknown.error or "")


def test_the_whole_tool_is_operator_only_and_registers_cleanly() -> None:
    tool, _ = _tool()
    assert tool.requires_operator and not tool.unlocked_operations
    assert tool.leaves_trace({"operation": "export"})
    assert not tool.leaves_trace({"operation": "status"})
    registry = ToolRegistry(embedder=None)  # type: ignore[arg-type]
    registry.register(tool)
    assert "backup" in registry
