"""``BackupService`` over a real scratch home: the logic behind the tool and the endpoints."""

from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.app.backup_service import BackupService, ChannelFileSender
from inaki.backup.wiring import build_backup_jobs
from inaki.config import AgentRegistry, ensure_user_config, load_global_config
from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.shared.channel_context import ChannelContext
from inaki.shared.errors import BackupError
from inaki.tools.builtin.file_delivery import FileDelivery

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


# -- the tool's sender: the shared FileDelivery core ---------------------------------


def _sender(
    ctx: ChannelContext | None, *, persisted: bool = False, limit: int | None = None
) -> tuple[ChannelFileSender, MagicMock]:
    adapter = MagicMock()
    adapter.channel_name = "gateway"
    adapter.capabilities.return_value = set(OutboundKind)
    adapter.send = AsyncMock()
    registry = ChannelOutboundRegistry()
    registry.register(adapter)
    delivery = FileDelivery(
        registry,
        lambda: ctx,
        tool_calls_persisted=persisted,
        max_bytes_by_channel={} if limit is None else {"gateway": limit},
    )
    return ChannelFileSender(delivery), adapter


_CTX = ChannelContext(channel_type="gateway", user_id="ana", chat_id="s-1", reply_to="ana/s-1")


async def test_the_sender_delivers_the_zip_as_a_file_to_the_conversation(tmp_path: Path) -> None:
    zip_path = tmp_path / "copy.zip"
    zip_path.write_bytes(b"PK" * 10)
    sender, adapter = _sender(_CTX, persisted=True)
    assert sender.check() is None
    assert await sender.send(zip_path, "Copia bk-1") is None
    adapter.send.assert_awaited_once_with(
        chat_id="ana/s-1",
        kind=OutboundKind.FILE,
        sources=[zip_path],
        caption="Copia bk-1",
        record_history=False,  # the tool loop already owns the row
    )


async def test_the_sender_refuses_without_a_live_conversation_or_over_the_limit(
    tmp_path: Path,
) -> None:
    zip_path = tmp_path / "copy.zip"
    zip_path.write_bytes(b"x" * 2048)
    none, _ = _sender(None)
    assert "solo funciona dentro de una conversación" in (none.check() or "")
    ephemeral, _ = _sender(
        ChannelContext(channel_type="gateway", user_id="ana", chat_id="s-1", ephemeral=True)
    )
    assert "efímera" in (ephemeral.check() or "")
    small, adapter = _sender(_CTX, limit=1024)
    assert "supera el límite" in (await small.send(zip_path, "c") or "")
    adapter.send.assert_not_awaited()


# -- "needed": what the chosen agents use, resolved by the server -------------------


@pytest.fixture
def needy(home: Path, tmp_path: Path) -> BackupService:
    (tmp_path / "ws").mkdir()
    ext = tmp_path / "ext"
    (ext / "clima").mkdir(parents=True)
    (ext / "clima" / "manifest.py").write_text("TOOLS = []\n")
    (ext / "otra").mkdir()
    (ext / "otra" / "manifest.py").write_text("TOOLS = []\n")
    (home / "config" / "global.yaml").write_text(
        f"workspace:\n  path: {tmp_path / 'ws'}\napp:\n  ext_dirs: [{ext}]\n"
    )
    _agent(home, "main", "bot")
    (home / "agents" / "main" / "bot" / "config.yaml").write_text(
        "delegation:\n  enabled: true\n  allowed_targets: [helper]\ntools:\n  pinned: [forecast]\n"
    )
    _agent(home, "main", "dev")
    _agent(home, "sub", "helper")
    _agent(home, "sub", "spare")
    ensure_user_config(home / "config", home / "agents")
    global_cfg, raw = load_global_config(home / "config")
    jobs = build_backup_jobs(home)
    jobs.start()
    return BackupService(
        jobs,
        home=home,
        global_cfg=global_cfg,
        registry=AgentRegistry(home / "agents", raw),
        tool_owner={"forecast": "clima"},
        retention_days=7,
    )


_LEAN = {"databases": [], "workspace": "none", "config": False}


async def test_needed_takes_the_sub_agents_and_extensions_the_agents_use(
    needy: BackupService,
) -> None:
    job = await needy.export(
        {"agents": ["bot"], "sub_agents": "needed", "extensions": "needed", **_LEAN}
    )
    done = await _finished(needy, str(job["id"]))
    assert done["state"] == "done", done
    selection = done["selection"]
    assert isinstance(selection, dict)
    assert selection["sub_agents"] == ["helper"]
    assert selection["extensions"] == ["clima"]


async def test_needed_for_an_agent_that_uses_nothing_is_none(needy: BackupService) -> None:
    job = await needy.export(
        {"agents": ["dev"], "sub_agents": "needed", "extensions": "needed", **_LEAN}
    )
    selection = (await _finished(needy, str(job["id"])))["selection"]
    assert isinstance(selection, dict)
    assert selection["sub_agents"] == [] and selection["extensions"] == []


async def test_only_lists_or_needed_are_accepted(needy: BackupService) -> None:
    with pytest.raises(BackupError, match="needed"):
        await needy.export({"agents": ["bot"], "sub_agents": "todos"})
    assert needy.status() == {"jobs": []}
