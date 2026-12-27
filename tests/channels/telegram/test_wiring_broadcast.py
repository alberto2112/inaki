"""
Tests de observabilidad del wiring de broadcast (``channels.telegram.wiring.build_broadcast``).

Historia del caso (``broadcast-arranque-observable``): ``build_broadcast``
parseaba ``channels.telegram`` con Pydantic dentro de un ``try/except``. Si el
bloque no validaba —el caso típico es un ``broadcast:`` en el formato viejo
(``port:`` suelto o ``remote:``), o sin ``auth``— el método hacía ``return`` y se
llevaba puestos DOS recursos: el transporte TCP y el rate limiter de grupos. El
daemon seguía arrancando con el bot de Telegram online, así que desde afuera se
veía "todo bien" con el puerto cerrado. El contrato de entonces era que ese
camino fuese ruidoso: nivel ERROR con la topología esperada en el mensaje.

Hoy la garantía es MÁS FUERTE y llega antes: ``channels`` se valida contra
el registro de canales en el propio ``AgentConfig``, así que una topología inválida
ni siquiera produce un ``AgentConfig`` — el arranque muere con el error de
validación y nunca se llega al wiring. Los tests de abajo fijan esa versión del
contrato: el bloque roto aborta la construcción, y el mensaje nombra el path del
canal para que el operador sepa dónde mirar.

El camino feliz se sigue ejerciendo sobre el método desestructurado con un
``self`` mínimo — construir un ``AppContainer`` real levantaría LLM, embeddings y
DBs sin aportar nada al caso.
"""

from __future__ import annotations


import pytest
from pydantic import ValidationError

from inaki.channels.telegram.wiring import build_broadcast
from inaki.config import (
    AgentConfig,
    ChatHistoryConfig,
    EmbeddingConfig,
    LLMConfig,
    MemoriesConfig,
)


def _agent_config(telegram: dict) -> AgentConfig:
    return AgentConfig(
        id="inaki",
        name="Inaki",
        description="agente de test",
        llm=LLMConfig(),
        embedding=EmbeddingConfig(),
        memories=MemoriesConfig(),
        chat_history=ChatHistoryConfig(),
        channels={"telegram": {"enabled": True, **telegram}},
    )


def test_valid_topology_wires_adapter_server():
    resources = build_broadcast(
        _agent_config(
            {"token": "t", "broadcast": {"auth": "s" * 16, "server": {"port": 6499}}},
        ),
    )

    assert resources is not None
    adapter = resources.broadcast
    assert adapter is not None
    assert adapter._role == "server"
    assert adapter._host == "0.0.0.0"  # el server escucha en toda la LAN
    assert adapter._port == 6499
    assert resources.egress is not None


@pytest.mark.parametrize(
    "broadcast_raw",
    [
        pytest.param({"auth": "s" * 16, "port": 6499}, id="formato-viejo-port"),
        pytest.param(
            {"remote": {"host": "192.168.1.50:6499", "auth": "s" * 16}}, id="formato-viejo-remote"
        ),
        pytest.param({"server": {"port": 6499}}, id="sin-auth"),
        pytest.param({"auth": "s" * 16, "server": {"port": 80}}, id="puerto-privilegiado"),
    ],
)
def test_invalid_topology_aborts_agent_config_construction(broadcast_raw):
    """Config que no valida ⇒ no hay ``AgentConfig``, así que no hay arranque.

    Antes este mismo bloque producía un ``AgentConfig`` sano y el fallo aparecía
    recién en el wiring, como un ERROR que el daemon se comía para seguir
    arrancando. Ahora muere en la construcción: es imposible que el operador vea
    el bot online con el puerto cerrado.
    """
    with pytest.raises(ValidationError) as exc_info:
        _agent_config({"token": "t", "broadcast": broadcast_raw})

    message = str(exc_info.value)
    assert "channels.telegram" in message, (
        "el error debe nombrar el path del canal para que el operador sepa qué "
        f"bloque revisar; dijo: {message!r}"
    )


def test_invalid_topology_does_not_reach_wiring_even_with_autonomous_groups():
    """El bloque roto se lleva el transporte Y el rate limiter — por eso aborta antes.

    Los dos recursos salen del MISMO parseo, así que un bloque inválido dejaba a
    un agente ``autonomous`` sin rate limiter y sin ninguna pista. El guard está
    ahora en la construcción del ``AgentConfig``: no hay config a medio validar
    que pueda llegar al wiring.
    """
    with pytest.raises(ValidationError) as exc_info:
        _agent_config(
            {
                "token": "t",
                "groups": {"behavior": "autonomous"},
                "broadcast": {"auth": "s" * 16, "port": 6499},  # formato viejo
            }
        )

    assert "channels.telegram" in str(exc_info.value)


def test_valid_autonomous_groups_do_wire_rate_limiter():
    """Control positivo: con la config sana el rate limiter de grupos se wirea.

    Cierra la pinza del test anterior — la garantía es "o wirea, o no arranca";
    nunca "arranca a medias".
    """
    resources = build_broadcast(
        _agent_config(
            {
                "token": "t",
                "groups": {"behavior": "autonomous", "rate_limiter_window": 45},
                "broadcast": {"auth": "s" * 16, "server": {"port": 6499}},
            }
        ),
    )

    assert resources is not None
    policy = resources.rate_limit
    assert policy.enabled, "un agente autonomous necesita la política de rate limit"
    assert policy.window_seconds == 45
