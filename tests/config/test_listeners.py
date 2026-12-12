"""``listeners``: config de nivel GLOBAL de los canales que escuchan (``modelo_global=``).

El módulo config no conoce ningún canal: cada canal registra su modelo global con
``registrar_canal(..., modelo_global=)`` y ``GlobalConfig.listeners`` lo valida contra
ese registro. Estos tests usan un canal FALSO registrado en el propio test.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from inaki.config import GlobalConfig, load_agent_config, load_global_config
from inaki.config.channels import (
    registered_channel,
    registered_channels,
    register_channel,
)
from inaki.config.introspection import (
    schema_fields,
    paths_fixed_at_runtime,
    secret_paths,
)
from inaki.config.schema._base import _ConfigBaseModel
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import write_agent


class _FakeChannelModel(BaseModel):
    """Modelo per-agente del canal falso."""

    flag: bool = False


class _FakeGlobalModel(_ConfigBaseModel):
    """Listener del canal falso."""

    host: str = "127.0.0.1"
    """Dirección donde escucha."""
    port: int = 6498
    """Puerto donde escucha."""
    clave: str = Field(default="", json_schema_extra={"secret": True})
    """Credencial del listener."""


@pytest.fixture(autouse=True)
def _fake_channels() -> Iterator[None]:
    """Registra dos canales falsos y restaura el registro tal cual estaba."""
    previous = dict(registered_channels())
    register_channel("falso", _FakeChannelModel, global_model=_FakeGlobalModel)
    register_channel("singlobal", _FakeChannelModel)
    yield
    from inaki.config import channels as modulo

    modulo._registry.clear()
    modulo._registry.update(previous)


_BASE_GLOBAL = (
    "app: {name: Test}\n"
    "llm: {provider: groq, model: m}\n"
    "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
    "memories: {db_filename: ':memory:'}\n"
    "chat_history: {db_filename: /tmp/h.db}\n"
)


def _home(tmp_path: Path, extra_global: str = "", agent: str = "") -> tuple[Path, Path]:
    cfg_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    cfg_dir.mkdir()
    agents_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(_BASE_GLOBAL + extra_global, encoding="utf-8")
    write_agent(agents_dir, "dev", agent or "name: Dev\ndescription: d\n")
    return cfg_dir, agents_dir


def test_registry_saves_global_model() -> None:
    assert registered_channel("falso").global_model is _FakeGlobalModel  # type: ignore[union-attr]
    assert registered_channel("singlobal").global_model is None  # type: ignore[union-attr]


def test_without_listeners_default_is_empty(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path)
    cfg, _raw = load_global_config(cfg_dir)
    assert cfg.listeners == {}


def test_valid_block_arrives_typed_with_defaults(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "listeners:\n  falso:\n    port: 7000\n")
    cfg, _raw = load_global_config(cfg_dir)

    block = cfg.listener("falso", _FakeGlobalModel)
    assert isinstance(block, _FakeGlobalModel)
    assert block.port == 7000
    assert block.host == "127.0.0.1"
    assert cfg.listener("otro", _FakeGlobalModel) is None


def test_null_block_counts_as_empty(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "listeners:\n  falso:\n")
    cfg, _raw = load_global_config(cfg_dir)
    assert cfg.listener("falso", _FakeGlobalModel) == _FakeGlobalModel()


def test_unknown_name_fails_naming_the_options(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "listeners:\n  nadie:\n    port: 1\n")
    with pytest.raises(ConfigError, match=r"listeners\.nadie.*falso"):
        load_global_config(cfg_dir)


def test_channel_without_global_model_fails(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "listeners:\n  singlobal:\n    port: 1\n")
    with pytest.raises(ConfigError, match=r"listeners\.singlobal.*falso"):
        load_global_config(cfg_dir)


def test_invalid_block_field_fails(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "listeners:\n  falso:\n    port: no_es_un_numero\n")
    with pytest.raises(ConfigError, match=r"listeners\.falso"):
        load_global_config(cfg_dir)


def test_unknown_block_field_fails_if_model_forbids_it() -> None:
    class _Strict(BaseModel):
        model_config = {"extra": "forbid"}
        a: int = 1

    register_channel("estricto", _FakeChannelModel, global_model=_Strict)
    with pytest.raises(ValueError, match=r"listeners\.estricto"):
        GlobalConfig.model_validate(_minimal_global(listeners={"estricto": {"typo": 1}}))


def test_listeners_does_not_touch_global_channels_block(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "channels:\n  telegram:\n    token: T\nlisteners:\n  falso: {}\n")
    cfg, _raw = load_global_config(cfg_dir)
    assert set(cfg.listeners) == {"falso"}


def test_agent_does_not_inherit_listeners(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path, "listeners:\n  falso:\n    port: 7000\n")
    _cfg, raw = load_global_config(cfg_dir)

    agent = load_agent_config("dev", agents_dir, raw)

    assert agent is not None
    assert "listeners" not in type(agent).model_fields
    assert "falso" not in agent.channels


def test_listeners_written_in_agent_fails_loudly(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(
        tmp_path,
        agent="id: dev\nname: Dev\ndescription: d\nlisteners:\n  falso:\n    port: 1\n",
    )
    _cfg, raw = load_global_config(cfg_dir)

    with pytest.raises(ConfigError, match=r"listeners.*GLOBAL.*config/global\.yaml"):
        load_agent_config("dev", agents_dir, raw)


def test_introspection_masks_listener_secret() -> None:
    assert "listeners.falso.clave" in secret_paths()
    fields = {c.path: c for c in schema_fields()}
    assert fields["listeners.falso.clave"].secret is True
    assert fields["listeners.falso.port"].secret is False
    assert fields["listeners.falso.port"].doc == "Puerto donde escucha."


def test_listeners_is_fixed_in_runtime_with_its_fields() -> None:
    fixed = paths_fixed_at_runtime()
    assert "listeners" in fixed
    assert "listeners.falso.port" in fixed


def test_reference_publishes_listener_section() -> None:
    from inaki.config.docs import generate_config_reference

    text = generate_config_reference()
    assert "listeners.falso" in text
    assert "Credencial del listener." in text


def _minimal_global(**extra: Any) -> dict[str, Any]:
    return {
        "app": {"name": "Test"},
        "llm": {"provider": "groq", "model": "m"},
        "embedding": {"provider": "e5_onnx", "model_dirname": "/tmp/m"},
        "memories": {"db_filename": ":memory:"},
        "chat_history": {"db_filename": "/tmp/h.db"},
        **extra,
    }
