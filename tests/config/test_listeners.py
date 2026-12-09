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
    canal_registrado,
    canales_registrados,
    registrar_canal,
)
from inaki.config.introspection import (
    campos_del_schema,
    paths_fijos_en_runtime,
    paths_secretos,
)
from inaki.config.schema._base import _ConfigBaseModel
from inaki.shared.errors import ConfigError
from tests.agentes_en_disco import escribir_agente


class _ModeloCanalFalso(BaseModel):
    """Modelo per-agente del canal falso."""

    flag: bool = False


class _ModeloGlobalFalso(_ConfigBaseModel):
    """Listener del canal falso."""

    host: str = "127.0.0.1"
    """Dirección donde escucha."""
    port: int = 6498
    """Puerto donde escucha."""
    clave: str = Field(default="", json_schema_extra={"secret": True})
    """Credencial del listener."""


@pytest.fixture(autouse=True)
def _canales_falsos() -> Iterator[None]:
    """Registra dos canales falsos y restaura el registro tal cual estaba."""
    previo = dict(canales_registrados())
    registrar_canal("falso", _ModeloCanalFalso, modelo_global=_ModeloGlobalFalso)
    registrar_canal("singlobal", _ModeloCanalFalso)
    yield
    from inaki.config import channels as modulo

    modulo._registro.clear()
    modulo._registro.update(previo)


_BASE_GLOBAL = (
    "app: {name: Test}\n"
    "llm: {provider: groq, model: m}\n"
    "embedding: {provider: e5_onnx, model_dirname: /tmp/m}\n"
    "memories: {db_filename: ':memory:'}\n"
    "chat_history: {db_filename: /tmp/h.db}\n"
)


def _home(tmp_path: Path, extra_global: str = "", agente: str = "") -> tuple[Path, Path]:
    cfg_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    cfg_dir.mkdir()
    agents_dir.mkdir()
    (cfg_dir / "global.yaml").write_text(_BASE_GLOBAL + extra_global, encoding="utf-8")
    escribir_agente(agents_dir, "dev", agente or "name: Dev\ndescription: d\n")
    return cfg_dir, agents_dir


def test_el_registro_guarda_el_modelo_global() -> None:
    assert canal_registrado("falso").modelo_global is _ModeloGlobalFalso  # type: ignore[union-attr]
    assert canal_registrado("singlobal").modelo_global is None  # type: ignore[union-attr]


def test_sin_listeners_el_default_es_vacio(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path)
    cfg, _raw = load_global_config(cfg_dir)
    assert cfg.listeners == {}


def test_un_bloque_valido_llega_tipado_con_defaults(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "listeners:\n  falso:\n    port: 7000\n")
    cfg, _raw = load_global_config(cfg_dir)

    bloque = cfg.listener("falso", _ModeloGlobalFalso)
    assert isinstance(bloque, _ModeloGlobalFalso)
    assert bloque.port == 7000
    assert bloque.host == "127.0.0.1"
    assert cfg.listener("otro", _ModeloGlobalFalso) is None


def test_un_bloque_nulo_vale_como_vacio(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "listeners:\n  falso:\n")
    cfg, _raw = load_global_config(cfg_dir)
    assert cfg.listener("falso", _ModeloGlobalFalso) == _ModeloGlobalFalso()


def test_un_nombre_desconocido_falla_nombrando_las_opciones(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "listeners:\n  nadie:\n    port: 1\n")
    with pytest.raises(ConfigError, match=r"listeners\.nadie.*falso"):
        load_global_config(cfg_dir)


def test_un_canal_sin_modelo_global_falla(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "listeners:\n  singlobal:\n    port: 1\n")
    with pytest.raises(ConfigError, match=r"listeners\.singlobal.*falso"):
        load_global_config(cfg_dir)


def test_un_campo_invalido_del_bloque_falla(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "listeners:\n  falso:\n    port: no_es_un_numero\n")
    with pytest.raises(ConfigError, match=r"listeners\.falso"):
        load_global_config(cfg_dir)


def test_un_campo_desconocido_del_bloque_falla_si_el_modelo_lo_prohibe() -> None:
    class _Estricto(BaseModel):
        model_config = {"extra": "forbid"}
        a: int = 1

    registrar_canal("estricto", _ModeloCanalFalso, modelo_global=_Estricto)
    with pytest.raises(ValueError, match=r"listeners\.estricto"):
        GlobalConfig.model_validate(_global_minimo(listeners={"estricto": {"typo": 1}}))


def test_listeners_no_toca_el_bloque_channels_del_global(tmp_path: Path) -> None:
    cfg_dir, _ = _home(tmp_path, "channels:\n  telegram:\n    token: T\nlisteners:\n  falso: {}\n")
    cfg, _raw = load_global_config(cfg_dir)
    assert set(cfg.listeners) == {"falso"}


def test_el_agente_no_hereda_listeners(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(tmp_path, "listeners:\n  falso:\n    port: 7000\n")
    _cfg, raw = load_global_config(cfg_dir)

    agente = load_agent_config("dev", agents_dir, raw)

    assert agente is not None
    assert "listeners" not in type(agente).model_fields
    assert "falso" not in agente.channels


def test_listeners_escrito_en_un_agente_falla_ruidoso(tmp_path: Path) -> None:
    cfg_dir, agents_dir = _home(
        tmp_path,
        agente="id: dev\nname: Dev\ndescription: d\nlisteners:\n  falso:\n    port: 1\n",
    )
    _cfg, raw = load_global_config(cfg_dir)

    with pytest.raises(ConfigError, match=r"listeners.*GLOBAL.*config/global\.yaml"):
        load_agent_config("dev", agents_dir, raw)


def test_la_introspeccion_enmascara_el_secreto_del_listener() -> None:
    assert "listeners.falso.clave" in paths_secretos()
    campos = {c.path: c for c in campos_del_schema()}
    assert campos["listeners.falso.clave"].secreto is True
    assert campos["listeners.falso.port"].secreto is False
    assert campos["listeners.falso.port"].doc == "Puerto donde escucha."


def test_listeners_es_fijo_en_runtime_con_sus_campos() -> None:
    fijos = paths_fijos_en_runtime()
    assert "listeners" in fijos
    assert "listeners.falso.port" in fijos


def test_la_referencia_publica_la_seccion_del_listener() -> None:
    from inaki.config.docs import generate_config_reference

    texto = generate_config_reference()
    assert "listeners.falso" in texto
    assert "Credencial del listener." in texto


def _global_minimo(**extra: Any) -> dict[str, Any]:
    return {
        "app": {"name": "Test"},
        "llm": {"provider": "groq", "model": "m"},
        "embedding": {"provider": "e5_onnx", "model_dirname": "/tmp/m"},
        "memories": {"db_filename": ":memory:"},
        "chat_history": {"db_filename": "/tmp/h.db"},
        **extra,
    }
