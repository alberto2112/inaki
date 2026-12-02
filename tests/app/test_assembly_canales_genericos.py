"""Los puntos de enganche del ensamblador para un canal que NO es Telegram.

Se prueban con un canal FALSO registrado en el propio test: voz y timestamp por
capacidad declarada (``ConVoz`` / ``ConTimestamp``), el cableado por agente
(``_CANALES_POR_AGENTE``) y los canales globales, construidos UNA vez
(``_CANALES_GLOBALES``).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from inaki.app import assembly
from inaki.app.assembly import _CanalGlobal, _CanalPorAgente, ensamblar, resolver_transcripcion
from inaki.app.runtime import AgentRuntime
from inaki.app.settings import build_run_agent_settings
from inaki.config import GlobalConfig, TranscriptionConfig
from inaki.config import channels as registro_canales
from inaki.config.channels import registrar_canal
from inaki.kernel.ports.channel_port import IChannel
from inaki.shared.channel_capacidades import ConTimestamp, ConVoz
from inaki.shared.errors import ConfigError, InakiError
from tests.app.conftest import RegistryFalso, agent_cfg, global_cfg


class _ModeloFalso(BaseModel):
    voice_enabled: bool = False
    add_llm_timestamp: bool = False


class _ModeloSinCapacidades(BaseModel):
    flag: bool = False


class _ListenerFalso(BaseModel):
    port: int = 1234


@pytest.fixture(autouse=True)
def _canales_falsos() -> Iterator[None]:
    previo = dict(registro_canales.canales_registrados())
    registrar_canal("falso", _ModeloFalso, modelo_global=_ListenerFalso)
    registrar_canal("mudo", _ModeloSinCapacidades)
    yield
    registro_canales._registro.clear()
    registro_canales._registro.update(previo)


def _cfg(channels: dict[str, Any], transcription: TranscriptionConfig | None = None):
    return agent_cfg("a", channels=channels, transcription=transcription)


# --- Protocols ----------------------------------------------------------------


def test_los_modelos_cumplen_las_capacidades_por_estructura() -> None:
    from inaki.channels.telegram.config import TelegramChannelConfig

    assert isinstance(TelegramChannelConfig(), ConVoz)
    assert isinstance(TelegramChannelConfig(), ConTimestamp)
    assert not isinstance(_ModeloSinCapacidades(), ConVoz)
    assert not isinstance(_ModeloSinCapacidades(), ConTimestamp)


# --- Voz por capacidad declarada ---------------------------------------------


def test_voz_declarada_por_un_canal_cualquiera_crea_el_provider() -> None:
    cfg = _cfg({"falso": {"voice_enabled": True}}, TranscriptionConfig(provider="groq", model="m"))
    cfg = cfg.model_copy(update={"providers": {"groq": _prov()}})
    assert resolver_transcripcion(cfg) is not None


def _prov():
    from inaki.config import ProviderConfig

    return ProviderConfig(api_key="k")


def test_ningun_canal_con_voz_no_crea_provider() -> None:
    assert resolver_transcripcion(_cfg({"mudo": {}})) is None
    assert resolver_transcripcion(_cfg({"falso": {"voice_enabled": False}})) is None
    assert resolver_transcripcion(_cfg({})) is None


def test_voz_de_un_canal_sin_transcription_es_error_que_nombra_el_canal() -> None:
    with pytest.raises(InakiError) as exc:
        resolver_transcripcion(_cfg({"falso": {"voice_enabled": True}}))
    msg = str(exc.value)
    assert "transcription" in msg
    assert "channels.falso.voice_enabled" in msg
    assert "a" in msg


def test_el_mensaje_de_telegram_no_cambia() -> None:
    with pytest.raises(InakiError) as exc:
        resolver_transcripcion(_cfg({"telegram": {"token": "t"}}))
    assert "channels.telegram.voice_enabled=True requiere" in str(exc.value)


# --- Timestamps por capacidad declarada ---------------------------------------


def test_timestamp_channels_sale_de_los_modelos() -> None:
    cfg = _cfg({"falso": {"add_llm_timestamp": True}, "telegram": {"add_llm_timestamp": True}})
    assert build_run_agent_settings(cfg).timestamp_channels == frozenset({"falso", "telegram"})


def test_timestamp_channels_solo_los_que_lo_piden() -> None:
    cfg = _cfg({"falso": {}, "mudo": {}, "telegram": {"add_llm_timestamp": True}})
    assert build_run_agent_settings(cfg).timestamp_channels == frozenset({"telegram"})
    assert build_run_agent_settings(_cfg({})).timestamp_channels == frozenset()


# --- Cableado por agente ------------------------------------------------------


def _ensamblar(
    home: Path, *agentes: Any, subs: list | None = None, gcfg: GlobalConfig | None = None
):
    registry = RegistryFalso(list(agentes), subs)
    return ensamblar(gcfg or global_cfg(), registry, config_dir=home / "config")  # type: ignore[arg-type]


def test_el_cableado_por_agente_corre_solo_para_quien_declara_el_canal(
    home: Path, bordes_falsos: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    vistos: list[str] = []

    def _cablear(b, global_cfg, harness, registros) -> None:
        vistos.append(b.cfg.id)
        registros.enlaces["falso"] = "enlace"

    monkeypatch.setattr(
        assembly,
        "_CANALES_POR_AGENTE",
        (*assembly._CANALES_POR_AGENTE, _CanalPorAgente("falso", _cablear)),
    )
    _ensamblar(home, agent_cfg("con", channels={"falso": {}}), agent_cfg("sin"))
    assert vistos == ["con"]


# --- Canales globales ---------------------------------------------------------


class _CanalFalso(IChannel):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...


def _gcfg_con_listener() -> GlobalConfig:
    return global_cfg().model_copy(update={"listeners": {"falso": _ListenerFalso(port=777)}})


def test_canal_global_se_construye_una_vez_con_agentes_filtrados_y_el_gate(
    home: Path, bordes_falsos: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    llamadas: list[tuple[Any, Mapping[str, AgentRuntime], Any]] = []
    canal = _CanalFalso()

    def _construir(listener, agentes, identity_gate):
        llamadas.append((listener, agentes, identity_gate))
        return canal

    monkeypatch.setattr(assembly, "_CANALES_GLOBALES", (_CanalGlobal("falso", _construir),))
    h = _ensamblar(
        home,
        agent_cfg("a1", channels={"falso": {}}),
        agent_cfg("a2"),
        agent_cfg("a3", channels={"falso": {}}),
        gcfg=_gcfg_con_listener(),
    )
    assert len(llamadas) == 1
    listener, agentes, gate = llamadas[0]
    assert listener.port == 777
    assert set(agentes) == {"a1", "a3"}
    assert agentes["a1"] is h.agents["a1"]
    assert gate == h.identity.identificar
    assert [c for c in h.channels if c is canal] == [canal]


def test_canal_global_sin_agentes_que_lo_declaren_no_se_construye(
    home: Path, bordes_falsos: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _construir(*a):
        raise AssertionError("no debía construirse")

    monkeypatch.setattr(assembly, "_CANALES_GLOBALES", (_CanalGlobal("falso", _construir),))
    h = _ensamblar(home, agent_cfg("a1"), gcfg=_gcfg_con_listener())
    assert h.channels == ()


def test_sin_agentes_que_declaren_un_canal_global_no_se_construye_nada(
    home: Path, bordes_falsos: AsyncMock
) -> None:
    assert [c.nombre for c in assembly._CANALES_GLOBALES] == ["android"]
    assert _ensamblar(home, agent_cfg("a1")).channels == ()


def test_canal_global_sin_bloque_listener_usa_los_defaults_del_modelo(
    home: Path, bordes_falsos: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    vistos: list[Any] = []

    def _construir(listener, agentes, gate):
        vistos.append(listener)
        return _CanalFalso()

    monkeypatch.setattr(assembly, "_CANALES_GLOBALES", (_CanalGlobal("falso", _construir),))
    _ensamblar(home, agent_cfg("a1", channels={"falso": {}}))
    assert vistos[0].port == 1234


def test_canal_global_cuyo_canal_no_declara_modelo_global_es_error_ruidoso(
    home: Path, bordes_falsos: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        assembly, "_CANALES_GLOBALES", (_CanalGlobal("mudo", lambda *a: _CanalFalso()),)
    )
    with pytest.raises(ConfigError, match="mudo"):
        _ensamblar(home, agent_cfg("a1", channels={"mudo": {}}))


def test_canal_global_que_no_se_puede_construir_no_tumba_el_arnes(
    home: Path, bordes_falsos: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _construir(*a):
        raise ValueError("puerto ocupado")

    monkeypatch.setattr(assembly, "_CANALES_GLOBALES", (_CanalGlobal("falso", _construir),))
    h = _ensamblar(home, agent_cfg("a1", channels={"falso": {}}))
    assert h.channels == ()
