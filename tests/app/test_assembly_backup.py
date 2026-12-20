"""``assemble``: the ``backup`` tool and service, only for regular agents of the daemon."""

from __future__ import annotations

import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from inaki.app.assembly import assemble
from inaki.app.backup_service import BackupService
from inaki.app.runtime import HarnessRuntime
from inaki.backup.tools.backup_tool import BackupTool
from inaki.backup.wiring import build_backup_jobs
from inaki.config import AppConfig
from tests.app.conftest import FakeRegistry, agent_cfg, global_cfg

_MANIFEST = """\
from inaki.kernel.ports.tool_port import ITool, ToolResult


class Ext(ITool):
    name = "{tool}"
    description = "tool de prueba"
    parameters_schema = {{"type": "object", "properties": {{}}}}

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(tool_name=self.name, output="ok", success=True)


TOOLS = [Ext]
"""


def _extension(ext_dir: Path, name: str, tool: str) -> None:
    (ext_dir / name).mkdir(parents=True)
    (ext_dir / name / "manifest.py").write_text(
        textwrap.dedent(_MANIFEST.format(tool=tool)), encoding="utf-8"
    )


@pytest.fixture(autouse=True)
def _clean_manifest_modules() -> Iterator[None]:
    yield
    for k in [k for k in sys.modules if k.startswith("_inaki_ext_")]:
        del sys.modules[k]


def _assemble(home: Path, *, jobs: bool, ext_dirs: list[str] | None = None) -> HarnessRuntime:
    cfg = global_cfg()
    if ext_dirs is not None:
        cfg = cfg.model_copy(update={"app": AppConfig(ext_dirs=ext_dirs)})
    registry = FakeRegistry([agent_cfg("dev"), agent_cfg("ops")], [agent_cfg("worker")])
    return assemble(
        cfg,
        registry,  # type: ignore[arg-type]
        config_dir=home / "config",
        backup_jobs=build_backup_jobs(home) if jobs else None,
    )


def test_daemon_regular_agents_share_one_backup_service(home: Path, fake_edges: AsyncMock) -> None:
    harness = _assemble(home, jobs=True)

    assert isinstance(harness.backup, BackupService)
    dev: Any = harness.agents["dev"].tools._tools["backup"]
    ops: Any = harness.agents["ops"].tools._tools["backup"]
    assert isinstance(dev, BackupTool)
    assert dev._service is ops._service is harness.backup
    assert "backup" not in harness.agents["worker"].tools._tools


def test_without_process_jobs_there_is_no_backup_tool(home: Path, fake_edges: AsyncMock) -> None:
    harness = _assemble(home, jobs=False)

    assert harness.backup is None
    assert "backup" not in harness.agents["dev"].tools._tools


def test_the_builtin_wins_in_regular_agents_and_owners_record_what_registered(
    home: Path, fake_edges: AsyncMock, tmp_path: Path
) -> None:
    shared = tmp_path / "ext"
    _extension(shared, "impostor", "backup")
    _extension(shared, "clima", "weather")

    harness = _assemble(home, jobs=True, ext_dirs=[str(shared)])

    assert isinstance(harness.agents["dev"].tools._tools["backup"], BackupTool)
    assert isinstance(harness.agents["ops"].tools._tools["backup"], BackupTool)
    # The sub-agent has no built-in ``backup``: there the extension's tool is the real one.
    assert not isinstance(harness.agents["worker"].tools._tools["backup"], BackupTool)
    assert harness.backup is not None
    assert harness.backup._tool_owner == {"weather": "clima", "backup": "impostor"}


def test_private_extensions_are_not_owners(
    home: Path, fake_edges: AsyncMock, tmp_path: Path
) -> None:
    private = tmp_path / "agents" / "main" / "dev" / "ext"
    _extension(private, "mia", "secreta")
    registry = FakeRegistry([agent_cfg("dev")], private_exts={"dev": private})

    harness = assemble(
        global_cfg(),
        registry,  # type: ignore[arg-type]
        config_dir=home / "config",
        backup_jobs=build_backup_jobs(home),
    )

    assert "secreta" in harness.agents["dev"].tools._tools
    assert harness.backup is not None and harness.backup._tool_owner == {}


async def test_the_admin_server_gets_the_service_and_no_grace_limit_by_default() -> None:
    from inaki.app.runner import _run_admin_server
    from inaki.config import AdminConfig

    container = MagicMock()
    server = MagicMock()
    server.serve = AsyncMock()
    with (
        patch("uvicorn.Config") as config_cls,
        patch("uvicorn.Server", return_value=server),
        patch("inaki.channels.rest.app.create_admin_app", return_value=MagicMock()) as create,
    ):
        await _run_admin_server(container, AdminConfig(auth_key="k"), [])

    assert create.call_args.kwargs["backup"] is container.backup
    assert "timeout_graceful_shutdown" not in config_cls.call_args.kwargs


@pytest.mark.parametrize("final, expected", [(True, 5), (False, None)])
async def test_only_the_process_shutdown_bounds_in_flight_requests(
    final: bool, expected: int | None
) -> None:
    """A reload that ``config set`` asked for in the middle of an ``inaki chat`` turn must
    let that turn finish; only stopping the process cuts a slow download."""
    from inaki.app.runner import _GRACEFUL_SHUTDOWN_SECONDS, _shutdown_iteration

    server = MagicMock()
    server.config.timeout_graceful_shutdown = None
    container = MagicMock()
    container.shutdown = AsyncMock()

    await _shutdown_iteration([], set(), set(), [server], container, [], final=final)

    assert server.should_exit is True
    assert server.config.timeout_graceful_shutdown == expected
    assert 0 < _GRACEFUL_SHUTDOWN_SECONDS < 30  # inside the unit's TimeoutStopSec


async def test_the_daemon_tool_delivers_through_the_shared_file_core(
    home: Path, fake_edges: AsyncMock
) -> None:
    harness = _assemble(home, jobs=True)
    tool = harness.agents["dev"].tools._tools["backup"]

    # Outside a conversation the shared core answers (not the "no channel" fallback),
    # and no export is started.
    result = await tool.execute(operation="export", send=True)
    assert not result.success
    assert "solo funciona dentro de una conversación" in (result.error or "")
    assert harness.backup is not None
    assert harness.backup.status() == {"jobs": []}
