"""Migración ``app.data_dir`` (nota ``data-dir``).

Un ``db_filename`` relativo se anclaba en el home; ahora cuelga de ``app.data_dir``.
La migración reescribe cada valor viejo a su equivalente nuevo para que siga
apuntando al MISMO fichero, y escribe ``app.data_dir`` al final como marca: sin la
marca el valor tiene el significado viejo, con ella el nuevo.
"""

from __future__ import annotations

import stat
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.config import load_agent_config, load_global_config
from inaki.config.home import set_inaki_home
from inaki.config.loader import migrate_data_dir
from tests.agents_on_disk import agent_dir, write_agent


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Path]:
    set_inaki_home(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "agents" / "main").mkdir(parents=True)
    (tmp_path / "agents" / "sub").mkdir(parents=True)
    yield tmp_path
    set_inaki_home(None)


def _global(home: Path, text: str) -> Path:
    path = home / "config" / "global.yaml"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def _read(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _migrate(home: Path) -> None:
    migrate_data_dir(home / "config", home / "agents")


def test_old_relative_values_keep_pointing_at_the_same_file(home: Path) -> None:
    """El layout real de L2: ``mem/`` para recuerdos e historial, el scheduler en la raíz."""
    path = _global(
        home,
        "app:\n  log_level: INFO\n"
        "memories:\n  db_filename: mem/memories.db\n"
        "chat_history:\n  db_filename: mem/context.db\n"
        "scheduler:\n  db_filename: scheduler.db\n"
        "identity:\n  db_filename: data/identity.db\n"
        "listeners:\n  gateway:\n    db_filename: data/gateway.db\n",
    )
    _migrate(home)

    data = _read(path)
    assert data["app"]["data_dir"] == "data"
    assert data["memories"]["db_filename"] == "../mem/memories.db"
    assert data["chat_history"]["db_filename"] == "../mem/context.db"
    assert data["scheduler"]["db_filename"] == "../scheduler.db"
    assert data["identity"]["db_filename"] == "identity.db"
    assert data["listeners"]["gateway"]["db_filename"] == "gateway.db"

    cfg, _ = load_global_config(home / "config")
    assert cfg.memories.db_filename == str(home / "mem" / "memories.db")
    assert cfg.chat_history.db_filename == str(home / "mem" / "context.db")
    assert cfg.scheduler.db_filename == str(home / "scheduler.db")
    assert cfg.identity.db_filename == str(home / "data" / "identity.db")
    listener = cfg.listener("gateway", GatewayListenerConfig)
    assert listener is not None and listener.db_filename == str(home / "data" / "gateway.db")


def test_agent_layers_are_rewritten_too(home: Path) -> None:
    _global(home, "app:\n  log_level: INFO\n")
    write_agent(
        home / "agents",
        "dev",
        {"name": "dev", "description": "d", "chat_history": {"db_filename": "dev/history.db"}},
    )
    write_agent(
        home / "agents",
        "helper",
        {"name": "h", "description": "d", "memories": {"db_filename": "data/helper.db"}},
        sub=True,
    )
    _migrate(home)

    dev_layer = agent_dir(home / "agents", "dev") / "config.yaml"
    sub_layer = agent_dir(home / "agents", "helper", sub=True) / "config.yaml"
    assert _read(dev_layer)["chat_history"]["db_filename"] == "../dev/history.db"
    assert _read(sub_layer)["memories"]["db_filename"] == "helper.db"

    _, global_raw = load_global_config(home / "config")
    dev = load_agent_config("dev", home / "agents", global_raw)
    assert dev is not None
    assert dev.chat_history.db_filename == str(home / "dev" / "history.db")


def test_absolute_and_special_values_are_left_alone(home: Path) -> None:
    path = _global(
        home,
        f"memories:\n  db_filename: {home}/data/inaki.db\n"
        "chat_history:\n  db_filename: ~/elsewhere/history.db\n"
        "scheduler:\n  db_filename: ':memory:'\n",
    )
    _migrate(home)

    data = _read(path)
    assert data["memories"]["db_filename"] == f"{home}/data/inaki.db"
    assert data["chat_history"]["db_filename"] == "~/elsewhere/history.db"
    assert data["scheduler"]["db_filename"] == ":memory:"
    assert data["app"]["data_dir"] == "data"


def test_runs_once(home: Path) -> None:
    """Con la marca escrita, un segundo arranque no vuelve a reescribir nada."""
    path = _global(home, "chat_history:\n  db_filename: history.db\n")
    write_agent(
        home / "agents",
        "dev",
        {"name": "dev", "description": "d", "memories": {"db_filename": "dev.db"}},
    )
    _migrate(home)
    first_global = path.read_text(encoding="utf-8")
    layer = agent_dir(home / "agents", "dev") / "config.yaml"
    first_layer = layer.read_text(encoding="utf-8")
    _migrate(home)

    assert path.read_text(encoding="utf-8") == first_global
    assert layer.read_text(encoding="utf-8") == first_layer
    assert _read(path)["chat_history"]["db_filename"] == "../history.db"
    assert _read(layer)["memories"]["db_filename"] == "../dev.db"


def test_global_with_data_dir_is_not_touched(home: Path) -> None:
    """Un ``global.yaml`` que ya declara ``data_dir`` habla el significado nuevo."""
    text = "app:\n  data_dir: bases\nchat_history:\n  db_filename: history.db\n"
    path = _global(home, text)
    _migrate(home)
    assert path.read_text(encoding="utf-8") == text


def test_comments_and_permissions_survive(home: Path) -> None:
    path = _global(
        home,
        "# cabecera del operador\nchat_history:\n  db_filename: data/history.db  # mío\n",
    )
    _migrate(home)
    text = path.read_text(encoding="utf-8")
    assert "# cabecera del operador" in text
    assert "# mío" in text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_missing_global_yaml_is_a_noop(home: Path) -> None:
    _migrate(home)
    assert not (home / "config" / "global.yaml").exists()


def test_crash_midway_is_completed_without_double_rewrite(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un proceso que muere a mitad deja capas migradas y la marca sin escribir. El
    reintento NO puede reescribirlas otra vez (``../dev.db`` → ``../../dev.db`` apunta a
    otro fichero, que vuelve vacío): termina la migración interrumpida."""
    import inaki.config.loader as loader

    path = _global(home, "chat_history:\n  db_filename: data/history.db\n")
    write_agent(
        home / "agents",
        "dev",
        {"name": "dev", "description": "d", "memories": {"db_filename": "dev.db"}},
    )
    layer = agent_dir(home / "agents", "dev") / "config.yaml"

    real_write = loader._write_layer
    calls = {"n": 0}

    def dies_on_second_layer(target: Path, text: str) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt  # el proceso muere: nada lo atrapa
        real_write(target, text)

    monkeypatch.setattr(loader, "_write_layer", dies_on_second_layer)
    with pytest.raises(KeyboardInterrupt):
        _migrate(home)
    assert _read(layer)["memories"]["db_filename"] == "../dev.db"  # ya migrada
    assert "data_dir" not in (_read(path).get("app") or {})  # marca sin escribir

    monkeypatch.setattr(loader, "_write_layer", real_write)
    _migrate(home)

    assert _read(layer)["memories"]["db_filename"] == "../dev.db"
    assert _read(path)["chat_history"]["db_filename"] == "history.db"
    assert _read(path)["app"]["data_dir"] == "data"
    assert not (home / "config" / ".data-dir-migration.json").exists()


def test_symlinked_layer_keeps_the_link_and_migrates_the_target(home: Path) -> None:
    """Un ``global.yaml`` que es un enlace (dotfiles) no se reemplaza por un fichero."""
    target = home / "dotfiles" / "global.yaml"
    target.parent.mkdir()
    target.write_text("chat_history:\n  db_filename: data/history.db\n", encoding="utf-8")
    link = home / "config" / "global.yaml"
    link.symlink_to(target)

    _migrate(home)

    assert link.is_symlink()
    assert _read(target)["app"]["data_dir"] == "data"
    assert _read(target)["chat_history"]["db_filename"] == "history.db"
