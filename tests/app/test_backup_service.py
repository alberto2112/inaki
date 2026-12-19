"""``BackupService`` over a real scratch home: the logic behind the tool and the endpoints."""

from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path

import pytest

from inaki.app.backup_service import BackupService
from inaki.backup.wiring import build_backup_jobs
from inaki.config import AgentRegistry, ensure_user_config, load_global_config
from inaki.shared.errors import BackupError

PASSWORD = "una contraseña larga"


def _agent(home: Path, kind: str, agent_id: str) -> None:
    folder = home / "agents" / kind / agent_id
    folder.mkdir(parents=True)
    (folder / "SOUL.md").write_text(f"---\nname: {agent_id}\ndescription: t\n---\nHola.\n")


@pytest.fixture
def service(home: Path, tmp_path: Path) -> BackupService:
    (tmp_path / "ws").mkdir()
    (home / "config" / "global.yaml").write_text(f"workspace:\n  path: {tmp_path / 'ws'}\n")
    _agent(home, "main", "bot")
    _agent(home, "main", "dev")
    ensure_user_config(home / "config", home / "agents")
    global_cfg, raw = load_global_config(home / "config")
    registry = AgentRegistry(home / "agents", raw)
    jobs = build_backup_jobs(home)
    jobs.start()
    return BackupService(
        jobs,
        home=home,
        global_cfg=global_cfg,
        registry=registry,
        tool_owner={},
        retention_days=global_cfg.backup.retention_days,
    )


async def _finished(service: BackupService, job_id: str) -> dict[str, object]:
    for _ in range(500):
        job = service.status(job_id)
        if job["state"] not in ("queued", "running"):
            return job
        await asyncio.sleep(0.01)
    raise AssertionError("the export never finished")


async def test_an_export_runs_in_the_background_and_can_be_downloaded(
    service: BackupService,
) -> None:
    queued = await service.export({"agents": ["bot"]})
    assert queued["state"] == "queued"
    done = await _finished(service, str(queued["id"]))

    assert done["state"] == "done"
    assert done["available"] is True
    assert done["download"] == f"/admin/backup/exports/{done['id']}/download"
    assert done["expires_at"] is not None  # 7 days by default
    path = service.download(str(done["id"]))
    assert path is not None and path.name.startswith("inaki-backup-")
    names = zipfile.ZipFile(path).namelist()
    assert any(n.startswith("agents/main/bot/") for n in names)
    assert not any(n.startswith("agents/main/dev/") for n in names)
    assert service.status()["jobs"][0]["id"] == done["id"]  # type: ignore[index]


async def test_the_password_turns_the_sensitive_tier_on_and_is_never_stored(
    service: BackupService, home: Path
) -> None:
    done = await _finished(service, str((await service.export({}, password=PASSWORD))["id"]))

    assert done["state"] == "done"
    assert done["selection"]["sensitive"] is True  # type: ignore[index]
    path = service.download(str(done["id"]))
    assert path is not None and "secrets.enc" in zipfile.ZipFile(path).namelist()
    for record in (home / "backups" / "jobs").iterdir():
        assert PASSWORD not in record.read_text()


@pytest.mark.parametrize(
    "fields, password, message",
    [
        ({"agents": ["ghost"]}, None, "ghost"),
        ({"agents": "bot"}, None, "lista de nombres"),
        ({"workspace": "half"}, None, "workspace"),
        ({"pasword": "x"}, None, "Campo desconocido"),
        ({}, "corta", "al menos 8"),
    ],
)
async def test_a_wrong_request_is_refused_before_any_job_exists(
    service: BackupService, fields: dict[str, object], password: str | None, message: str
) -> None:
    with pytest.raises(BackupError, match=message):
        await service.export(fields, password=password)
    assert service.status() == {"jobs": []}


async def test_a_done_export_whose_zip_is_gone_is_no_longer_available(
    service: BackupService,
) -> None:
    done = await _finished(service, str((await service.export({"agents": []}))["id"]))
    path = service.download(str(done["id"]))
    assert path is not None
    path.unlink()

    again = service.status(str(done["id"]))
    assert again["available"] is False
    assert "ya no está" in str(again["note"])
    assert "download" not in again
    assert service.download(str(done["id"])) is None


async def test_status_of_an_unknown_job_is_an_error(service: BackupService) -> None:
    with pytest.raises(BackupError, match="No existe"):
        service.status("bk-000000000000")


async def test_the_catalog_reports_the_retention(service: BackupService) -> None:
    catalog = await service.catalog()
    assert catalog["retention_days"] == 7
    assert json.dumps(catalog)  # serializable for the tool result
