"""``app.data_dir``: la raíz de las bases de datos de la instancia (nota ``data-dir``).

Un ``db_filename`` relativo (``memories``, ``chat_history``, ``identity``, ``scheduler``,
``listeners.gateway``) se ancla en ``data_dir``, no en el home. Un path absoluto gana.
``data_dir`` es global: ninguna capa de agente lo cambia.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.config import ensure_user_config, load_agent_config, load_global_config
from inaki.config import schema as cs
from inaki.config.home import get_data_dir, set_data_dir, set_inaki_home
from inaki.config.loader import _render_default_global_yaml
from tests.agents_on_disk import write_agent


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Path]:
    set_inaki_home(tmp_path)
    yield tmp_path
    set_inaki_home(None)


def _write_global(home: Path, data: dict) -> tuple[Path, Path]:
    config_dir, agents_dir = home / "config", home / "agents"
    ensure_user_config(config_dir, agents_dir)
    raw = yaml.safe_load((config_dir / "global.yaml").read_text(encoding="utf-8"))
    for block, values in data.items():
        raw.setdefault(block, {}).update(values)
    (config_dir / "global.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    return config_dir, agents_dir


def test_data_dir_defaults_to_data_under_home(home: Path) -> None:
    assert cs.AppConfig().data_dir == str(home / "data")
    assert get_data_dir() == home / "data"


def test_relative_db_filenames_anchor_in_data_dir(home: Path) -> None:
    set_data_dir(home / "bases")
    assert cs.MemoriesConfig().db_filename == str(home / "bases" / "inaki.db")
    assert cs.ChatHistoryConfig().db_filename == str(home / "bases" / "history.db")
    assert cs.SchedulerConfig().db_filename == str(home / "bases" / "scheduler.db")
    assert cs.IdentityConfig().db_filename == str(home / "bases" / "identity.db")
    assert GatewayListenerConfig().db_filename == str(home / "bases" / "gateway.db")


def test_absolute_db_filename_wins_over_data_dir(home: Path, tmp_path: Path) -> None:
    set_data_dir(home / "bases")
    absolute = tmp_path / "elsewhere" / "h.db"
    assert cs.ChatHistoryConfig(db_filename=str(absolute)).db_filename == str(absolute)
    assert cs.MemoriesConfig(db_filename=":memory:").db_filename == ":memory:"


def test_parent_segments_are_normalized(home: Path) -> None:
    """``../mem/context.db`` (lo que escribe la migración) resuelve a una ruta limpia."""
    set_data_dir(home / "data")
    assert cs.ChatHistoryConfig(db_filename="../mem/context.db").db_filename == str(
        home / "mem" / "context.db"
    )


def test_set_inaki_home_resets_data_dir(home: Path, tmp_path: Path) -> None:
    set_data_dir(home / "bases")
    other = tmp_path / "otro"
    set_inaki_home(other)
    assert get_data_dir() == other / "data"


def test_global_yaml_data_dir_moves_every_database(home: Path) -> None:
    config_dir, agents_dir = _write_global(
        home, {"app": {"data_dir": "bases"}, "listeners": {"gateway": {}}}
    )
    global_cfg, global_raw = load_global_config(config_dir)
    bases = home / "bases"
    assert global_cfg.app.data_dir == str(bases)
    assert global_cfg.memories.db_filename == str(bases / "inaki.db")
    assert global_cfg.chat_history.db_filename == str(bases / "history.db")
    assert global_cfg.scheduler.db_filename == str(bases / "scheduler.db")
    assert global_cfg.identity.db_filename == str(bases / "identity.db")
    listener = global_cfg.listener("gateway", GatewayListenerConfig)
    assert listener is not None and listener.db_filename == str(bases / "gateway.db")
    # Lo que no es una base de datos sigue relativo al home.
    assert global_cfg.scheduler.fallback_log_filename == str(home / "data/scheduler-fallback.log")

    write_agent(agents_dir, "dev", {"name": "dev", "description": "d"})
    agent = load_agent_config("dev", agents_dir, global_raw)
    assert agent is not None
    assert agent.chat_history.db_filename == str(bases / "history.db")


def test_agent_layer_relative_db_filename_isolates_inside_data_dir(home: Path) -> None:
    config_dir, agents_dir = _write_global(home, {"app": {"data_dir": "bases"}})
    _, global_raw = load_global_config(config_dir)
    write_agent(
        agents_dir,
        "dev",
        {"name": "dev", "description": "d", "chat_history": {"db_filename": "dev/history.db"}},
    )
    agent = load_agent_config("dev", agents_dir, global_raw)
    assert agent is not None
    assert agent.chat_history.db_filename == str(home / "bases" / "dev" / "history.db")


def test_agent_layer_resolves_against_its_global_data_dir(home: Path) -> None:
    """El agente se resuelve contra el ``data_dir`` del ``global_raw`` que recibe,
    aunque entre medias se haya cargado otra config."""
    config_dir, agents_dir = _write_global(home, {"app": {"data_dir": "bases"}})
    _, global_raw = load_global_config(config_dir)
    set_data_dir(home / "otra")
    write_agent(agents_dir, "dev", {"name": "dev", "description": "d"})
    agent = load_agent_config("dev", agents_dir, global_raw)
    assert agent is not None
    assert agent.memories.db_filename == str(home / "bases" / "inaki.db")


def test_rendered_global_yaml_keeps_paths_relative(home: Path) -> None:
    """El ``global.yaml`` inicial no fija rutas absolutas: se reancla con ``--home`` y
    ``data_dir`` mueve las bases."""
    data = yaml.safe_load(_render_default_global_yaml())
    assert data["app"]["data_dir"] == "data"
    assert data["app"]["ext_dirs"] == ["ext"]
    assert data["memories"]["db_filename"] == "inaki.db"
    assert data["chat_history"]["db_filename"] == "history.db"
    assert data["scheduler"]["db_filename"] == "scheduler.db"
    assert data["scheduler"]["fallback_log_filename"] == "data/scheduler-fallback.log"
    assert data["identity"]["db_filename"] == "identity.db"
    assert data["embedding"]["cache_filename"] == "data/embedding_cache.db"
    assert str(home) not in _render_default_global_yaml()
