"""``assemble``: el proceso entero desde config, sin LLM ni embedding reales.

Cubre lo que antes probaban los tests del ``AppContainer``: el init de dos
pasadas (delegación recién cuando existen todos los agentes), qué tools
built-in tiene un agente, el registro de bots y el acceso por id.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from inaki.agents.delegation.delegate_tool import DelegateTool
from inaki.app.assembly import assemble
from inaki.app.runtime import AgentRuntime, HarnessRuntime
from inaki.config import AgentDelegationConfig
from inaki.shared.errors import AgentNotFoundError
from tests.app.conftest import FakeRegistry, agent_cfg, global_cfg

_BUILTINS = {
    "knowledge_search",
    "knowledge_admin",
    "memory",
    "search_history",
    "tool_output",
    "web_search",
    "read_file",
    "write_file",
    "patch_file",
    "edit_file",
    "config",
    "scheduler",
}


def _assemble(home: Path, *agents: object, subs: list | None = None) -> HarnessRuntime:
    registry = FakeRegistry(list(agents), subs)  # type: ignore[arg-type]
    return assemble(global_cfg(), registry, config_dir=home / "config")  # type: ignore[arg-type]


def test_two_passes_delegation_is_wired_when_all_exist(home: Path, fake_edges: AsyncMock) -> None:
    """A delega en B (sub-agente); C no delega. Solo A tiene ``delegate``."""
    a = agent_cfg("agent-a", delegation_enabled=True, allowed_targets=["agent-b"])
    b = agent_cfg("agent-b")
    c = agent_cfg("agent-c")

    harness = _assemble(home, a, c, subs=[b])

    assert set(harness.agents) == {"agent-a", "agent-b", "agent-c"}
    assert isinstance(harness.agents["agent-a"].tools._tools["delegate"], DelegateTool)
    assert "delegate" not in harness.agents["agent-b"].tools._tools
    assert "delegate" not in harness.agents["agent-c"].tools._tools


def test_each_regular_agent_has_builtins_and_sub_agent_has_no_scheduler(
    home: Path, fake_edges: AsyncMock
) -> None:
    harness = _assemble(home, agent_cfg("dev"), subs=[agent_cfg("worker")])

    dev = harness.agents["dev"]
    assert _BUILTINS <= set(dev.tools._tools), _BUILTINS - set(dev.tools._tools)
    assert dev.schedule_task is harness.scheduler.use_case
    assert dev.manual_task_runner is harness.scheduler.service
    worker = harness.agents["worker"]
    assert "scheduler" not in worker.tools._tools
    assert worker.schedule_task is None and worker.manual_task_runner is None


def test_runtime_is_immutable_and_its_nones_are_by_config(
    home: Path, fake_edges: AsyncMock
) -> None:
    """Sin token de Telegram ni fotos: los campos wired por el harness son ``None``
    porque la capacidad no está configurada, y el objeto no se puede mutar."""
    harness = _assemble(home, agent_cfg("dev"))

    dev = harness.agents["dev"]
    assert isinstance(dev, AgentRuntime)
    assert dev.process_photo is None
    assert dev.broadcast_egress is None and dev.telegram_file_repo is None
    assert harness.channels == () and harness.telegram_bots == {}
    with pytest.raises(AttributeError):
        dev.process_photo = None  # type: ignore[misc]


def test_get_agent_names_the_available_ones(home: Path, fake_edges: AsyncMock) -> None:
    harness = _assemble(home, agent_cfg("dev"))

    assert harness.get_agent("dev").agent_config.id == "dev"
    with pytest.raises(AgentNotFoundError, match="dev"):
        harness.get_agent("ghost")


def test_dispatcher_resolves_agents_by_late_binding(home: Path, fake_edges: AsyncMock) -> None:
    """El dispatcher se construye en la pasada 2 con un dict vacío; al final del
    ensamblado ese MISMO dict tiene los runtimes."""
    harness = _assemble(home, agent_cfg("dev"))

    assert harness.dispatcher._agents["dev"] is harness.agents["dev"]


async def test_startup_and_shutdown_start_and_stop_services(
    home: Path, fake_edges: AsyncMock
) -> None:
    harness = _assemble(home, agent_cfg("dev"))

    await harness.startup()
    try:
        assert harness.scheduler.service._task is not None
    finally:
        await harness.shutdown()


# --- cola de background: store durable y workdirs (bg-delegation-transcript, F6) -------------


def test_queue_receives_store_in_data_directory_without_opening_it(
    home: Path, fake_edges: AsyncMock
) -> None:
    """El store es del tier harness-global: UN fichero junto al ``history.db`` (mismo patrón
    que ``faces.db`` / ``telegram_files.db``). Ensamblar es sync y no toca el disco: el store
    se abre recién en ``start()`` de la cola."""
    from inaki.agents.delegation.sqlite_task_store import SQLiteBackgroundTaskStore

    harness = _assemble(home, agent_cfg("dev"), agent_cfg("ops"))

    store = harness.background_queue._store
    assert isinstance(store, SQLiteBackgroundTaskStore)
    assert store._path == home / "data" / "background_tasks.db"
    assert store._db is None  # no se abrió
    assert not store._path.exists()  # ni se creó el fichero


async def test_startup_opens_store_and_shutdown_closes_it(
    home: Path, fake_edges: AsyncMock
) -> None:
    harness = _assemble(home, agent_cfg("dev"))
    store = harness.background_queue._store
    assert store is not None

    await harness.startup()
    try:
        assert store._db is not None  # type: ignore[attr-defined]
        assert (home / "data" / "background_tasks.db").exists()
    finally:
        await harness.shutdown()

    assert store._db is None  # type: ignore[attr-defined]


def test_with_flag_caller_has_workdir_and_roots_are_those_of_regulars(
    home: Path, fake_edges: AsyncMock
) -> None:
    """REQ-BGW-1 S2: ``grant_workdir`` en un agente solo le da workdir a ese agente; los
    sub-agentes no delegan, así que no aportan raíz."""
    with_ = agent_cfg("ana", delegation=AgentDelegationConfig(enabled=True, grant_workdir=True))
    without = agent_cfg("beto", delegation=AgentDelegationConfig(enabled=True))

    harness = _assemble(home, with_, without, subs=[agent_cfg("worker")])

    manager = harness.background_queue._workdirs
    assert manager is not None
    assert manager.has_workdir("ana") is True
    assert manager.has_workdir("beto") is False
    assert set(manager._workspaces) == {"ana", "beto"}  # el sub-agente no tiene raíz
    assert (
        manager._workspaces["ana"]
        == Path(harness.agents["ana"].agent_config.workspace.path).resolve()
    )


def test_without_flag_nobody_has_workdir_but_manager_exists(
    home: Path, fake_edges: AsyncMock
) -> None:
    """El gestor se construye SIEMPRE: ``inspect`` y la poda lo necesitan aunque ningún
    caller tenga el flag (una fila vieja puede traer un workdir)."""
    harness = _assemble(home, agent_cfg("dev", delegation_enabled=True))

    manager = harness.background_queue._workdirs
    assert manager is not None
    assert manager.has_workdir("dev") is False


def test_flag_without_delegation_enabled_gives_no_workdir(
    home: Path, fake_edges: AsyncMock
) -> None:
    """Sin ``delegate`` el agente no puede encolar nada: el flag solo vale con ``enabled``."""
    cfg = agent_cfg("dev", delegation=AgentDelegationConfig(enabled=False, grant_workdir=True))

    harness = _assemble(home, cfg)

    assert harness.background_queue._workdirs.has_workdir("dev") is False  # type: ignore[union-attr]


# --- bases harness-global sin clave propia en ``app.data_dir`` (data-dir, S5) -----------------


def _store_path(harness: HarnessRuntime) -> Path:
    from inaki.agents.delegation.sqlite_task_store import SQLiteBackgroundTaskStore

    store = harness.background_queue._store
    assert isinstance(store, SQLiteBackgroundTaskStore)
    return store._path


def _agent_with_history_in(directory: str, agent_id: str = "dev") -> object:
    from inaki.config import ChatHistoryConfig

    history = ChatHistoryConfig(db_filename=f"{directory}/h.db")
    return agent_cfg(agent_id).model_copy(update={"chat_history": history})


@pytest.mark.parametrize("filename", ["background_tasks.db", "faces.db", "telegram_files.db"])
def test_keyless_db_left_next_to_an_agent_history_aborts(
    home: Path, fake_edges: AsyncMock, filename: str
) -> None:
    """Antes vivían junto al historial del primer agente. Si siguen ahí y no en
    ``data_dir``, crearlas vacías perdería delegaciones, caras o el índice de Telegram."""
    from inaki.shared.errors import ConfigError

    (home / "mem").mkdir()
    (home / "mem" / filename).write_bytes(b"old")

    with pytest.raises(ConfigError) as exc_info:
        _assemble(home, _agent_with_history_in("../mem"))

    message = str(exc_info.value)
    assert str(home / "mem" / filename) in message
    assert str(home / "data" / filename) in message
    assert not (home / "data" / filename).exists()


def test_keyless_db_already_in_data_dir_wins(home: Path, fake_edges: AsyncMock) -> None:
    """Con la base ya en ``data_dir``, una copia vieja junto al historial no bloquea."""
    (home / "mem").mkdir()
    (home / "mem" / "faces.db").write_bytes(b"old")
    (home / "data" / "faces.db").write_bytes(b"new")

    harness = _assemble(home, _agent_with_history_in("../mem"))

    assert _store_path(harness) == home / "data" / "background_tasks.db"


def test_keyless_dbs_follow_data_dir_not_the_first_agent(home: Path, fake_edges: AsyncMock) -> None:
    """Mover el historial de un agente ya no arrastra las bases harness-global."""
    harness = _assemble(home, _agent_with_history_in("../mem"), _agent_with_history_in("x", "ops"))

    assert _store_path(harness) == home / "data" / "background_tasks.db"
