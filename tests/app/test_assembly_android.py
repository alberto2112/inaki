"""El canal Android se engancha como canal global: solo se construye si un agente lo declara."""

from __future__ import annotations

from inaki.app.assembly import _CANALES_GLOBALES
from inaki.channels.android.channel import AndroidChannel
from inaki.channels.android.config import AndroidListenerConfig
from inaki.channels.android.wiring import build_android_channel
from tests.channels.android.conftest import agente_falso
from tests.conftest import FakeIdentityGate


def test_android_esta_en_los_canales_globales() -> None:
    entrada = {c.nombre: c for c in _CANALES_GLOBALES}["android"]
    assert entrada.construir is build_android_channel


def test_el_builder_devuelve_un_ichannel_con_nombre(tmp_path, monkeypatch) -> None:
    from inaki.config.home import set_inaki_home

    set_inaki_home(tmp_path)
    try:
        canal = build_android_channel(
            AndroidListenerConfig(),
            {"dev": agente_falso("dev")},
            FakeIdentityGate(),  # type: ignore[dict-item]
        )
    finally:
        set_inaki_home(None)
    assert isinstance(canal, AndroidChannel)
    assert canal.name == "android"


def test_se_construye_solo_si_un_agente_declara_channels_android(home, bordes_falsos) -> None:
    from inaki.config import GlobalConfig  # noqa: F401
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_canales_genericos import _ensamblar

    sin = _ensamblar(home, agent_cfg("a1"))
    con = _ensamblar(
        home, agent_cfg("a1"), agent_cfg("a2", channels={"android": {"voice_enabled": False}})
    )

    assert not [c for c in sin.channels if isinstance(c, AndroidChannel)]
    androids = [c for c in con.channels if isinstance(c, AndroidChannel)]
    assert len(androids) == 1
