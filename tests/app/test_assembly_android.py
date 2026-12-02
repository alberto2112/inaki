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


def test_el_outbound_de_android_se_registra_solo_para_quien_declara_el_canal(
    home, bordes_falsos
) -> None:
    from inaki.channels.android.outbound import AndroidChannelOutbound
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_canales_genericos import _ensamblar

    h = _ensamblar(
        home, agent_cfg("a1"), agent_cfg("a2", channels={"android": {"voice_enabled": False}})
    )

    outbound = h.agents["a2"].channel_outbound_registry.get("android")
    assert isinstance(outbound, AndroidChannelOutbound)
    assert "android" not in h.agents["a1"].channel_outbound_registry.list_channels()
    # bg-N vuelve a su sesión solo si el router ve un canal conversacional vivo.
    assert h.router.is_conversational("android", "a2") is True
    assert h.router.is_conversational("android", "a1") is False


async def test_el_outbound_resuelve_el_canal_global_por_enlace_tardio(home, bordes_falsos) -> None:
    """Se registra en la pasada 3, pero apunta al ``AndroidChannel`` que nace en la 5."""
    import pytest

    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_canales_genericos import _ensamblar

    h = _ensamblar(home, agent_cfg("a2", channels={"android": {"voice_enabled": False}}))
    canal = next(c for c in h.channels if isinstance(c, AndroidChannel))
    outbound = h.agents["a2"].channel_outbound_registry.get("android")

    # Llega a ``EntregaProactiva`` del canal real (no un RuntimeError de "canal no disponible"):
    # el usuario no existe, y eso solo lo sabe la entrega.
    from inaki.kernel.domain.outbound_kind import OutboundKind

    assert canal.entrega is not None
    with pytest.raises(ValueError, match="fantasma"):
        await outbound.send(chat_id="fantasma", kind=OutboundKind.TEXT, text="hola")
