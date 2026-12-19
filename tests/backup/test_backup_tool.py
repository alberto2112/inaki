"""Tool ``backup``: translates to the service and never lets a password through."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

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

    def download(self, job_id: str) -> Path | None:
        return None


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


# -- delivery to the conversation ------------------------------------------------


class JobService(FakeService):
    """A job that finishes after ``polls_until_done`` status reads, with a ZIP on disk."""

    def __init__(self, zip_path: Path, *, polls_until_done: int = 1, final: str = "done") -> None:
        super().__init__()
        self.zip_path = zip_path
        self.polls = polls_until_done
        self.final = final

    def status(self, job_id: str | None = None) -> dict[str, object]:
        if job_id is None:
            return {"jobs": []}
        if job_id != "bk-000000000001":
            raise BackupError(f"No existe la exportación {job_id}.")
        self.polls -= 1
        if self.polls > 0:
            return {"id": job_id, "state": "running", "available": False}
        done = self.final == "done"
        return {
            "id": job_id,
            "state": self.final,
            "available": done,
            "size_human": "3.3 KB",
            "expires_at": "2026-12-26T19:53:22+00:00",
            **({} if done else {"error": "Disco lleno."}),
        }

    def download(self, job_id: str) -> Path | None:
        return self.zip_path if self.final == "done" else None


class FakeSender:
    def __init__(self, *, refuse: str | None = None, fail: str | None = None) -> None:
        self.refuse = refuse
        self.fail = fail
        self.sent: list[tuple[Path, str]] = []

    def check(self) -> str | None:
        return self.refuse

    async def send(self, path: Path, caption: str) -> str | None:
        if self.fail:
            return self.fail
        self.sent.append((path, caption))
        return None


def _delivering(
    tmp_path: Path, sender: FakeSender, **service_kw: Any
) -> tuple[BackupTool, JobService]:
    zip_path = tmp_path / "inaki-backup.zip"
    zip_path.write_bytes(b"PK")
    service = JobService(zip_path, **service_kw)
    return BackupTool(service, sender, wait_seconds=1.0, poll_seconds=0.01), service


async def test_export_with_send_waits_for_the_job_and_delivers_the_zip(tmp_path: Path) -> None:
    sender = FakeSender()
    tool, service = _delivering(tmp_path, sender, polls_until_done=3)
    result = await tool.execute(operation="export", agents=["bot"], send=True)
    assert result.success, result.error
    payload = json.loads(result.output)
    assert payload["sent"] is True and payload["state"] == "done"
    assert service.exported == [{"agents": ["bot"]}]  # ``send`` is not part of the selection
    [(path, caption)] = sender.sent
    assert path == service.zip_path
    assert "bk-000000000001" in caption and "3.3 KB" in caption


async def test_send_delivers_a_finished_job(tmp_path: Path) -> None:
    sender = FakeSender()
    tool, service = _delivering(tmp_path, sender)
    result = await tool.execute(operation="send", job_id="bk-000000000001")
    assert result.success and json.loads(result.output)["sent"] is True
    assert sender.sent[0][0] == service.zip_path
    missing = await tool.execute(operation="send")
    assert not missing.success and "job_id" in (missing.error or "")


async def test_a_job_still_running_after_the_wait_is_reported_not_failed(tmp_path: Path) -> None:
    sender = FakeSender()
    tool, _ = _delivering(tmp_path, sender, polls_until_done=10_000)
    result = await tool.execute(operation="send", job_id="bk-000000000001")
    assert result.success
    payload = json.loads(result.output)
    assert payload["sent"] is False and payload["state"] == "running"
    assert "send" in payload["note"] and "bk-000000000001" in payload["note"]
    assert sender.sent == []


async def test_a_conversation_that_cannot_receive_files_starts_no_job(tmp_path: Path) -> None:
    sender = FakeSender(refuse="backup solo funciona dentro de una conversación activa.")
    tool, service = _delivering(tmp_path, sender)
    result = await tool.execute(operation="export", send=True)
    assert not result.success and "conversación activa" in (result.error or "")
    assert service.exported == []
    refused = await tool.execute(operation="send", job_id="bk-000000000001")
    assert not refused.success and sender.sent == []


async def test_without_a_delivery_channel_send_is_refused(tmp_path: Path) -> None:
    zip_path = tmp_path / "z.zip"
    zip_path.write_bytes(b"PK")
    service = JobService(zip_path)
    tool = BackupTool(service)
    for kwargs in ({"operation": "export", "send": True}, {"operation": "send", "job_id": "x"}):
        result = await tool.execute(**kwargs)
        assert not result.success and "entregar" in (result.error or "")
    assert service.exported == []


async def test_a_failed_or_unknown_job_is_not_sent(tmp_path: Path) -> None:
    sender = FakeSender()
    tool, _ = _delivering(tmp_path, sender, final="failed")
    failed = await tool.execute(operation="send", job_id="bk-000000000001")
    assert not failed.success and "Disco lleno." in (failed.error or "")
    unknown = await tool.execute(operation="send", job_id="bk-ffffffffffff")
    assert not unknown.success and "No existe" in (unknown.error or "")
    assert sender.sent == []


async def test_a_delivery_failure_says_where_the_copy_still_is(tmp_path: Path) -> None:
    sender = FakeSender(fail="'z.zip' supera el límite de 50 MB. No se envió nada.")
    tool, _ = _delivering(tmp_path, sender)
    result = await tool.execute(operation="send", job_id="bk-000000000001")
    assert not result.success
    assert "50 MB" in (result.error or "") and "/admin/backup/ui" in (result.error or "")


async def test_a_send_that_is_not_a_boolean_is_refused(tmp_path: Path) -> None:
    sender = FakeSender()
    tool, service = _delivering(tmp_path, sender)
    result = await tool.execute(operation="export", send="true")
    assert not result.success and "'send'" in (result.error or "")
    assert service.exported == [] and sender.sent == []


async def test_needed_reaches_the_service_as_is() -> None:
    tool, service = _tool()
    result = await tool.execute(
        operation="export", agents=["bot"], sub_agents="needed", extensions="needed"
    )
    assert result.success
    assert service.exported == [{"agents": ["bot"], "sub_agents": "needed", "extensions": "needed"}]
    schema = tool.parameters_schema["properties"]
    assert {"type": "string", "enum": ["needed"]} in schema["sub_agents"]["anyOf"]
