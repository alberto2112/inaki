"""
Tests del aviso por bloque ``broadcast:`` escrito en un nivel que nadie lee.

Caso real (2026-08-15): el operador tenía

    broadcast:
      auth: "..."
      port: 14863

fuera de ``channels.telegram``. ``assemble_agent_config`` solo copia ``channels``,
así que la clave se descartaba y el wiring ni se enteraba: el daemon arrancaba
sano, el puerto cerrado, y **cero logs a cualquier nivel** — ni siquiera el error
de topología vieja, porque el bloque nunca llegó al parser.

El contrato: si hay un ``broadcast:`` en un path que el wiring no lee, sale un
WARNING nombrando el path válido.
"""

from __future__ import annotations

import logging

import pytest

from inaki.config import load_agent_config
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import write_agent

GLOBAL_MINIMAL = {
    "llm": {"provider": "openai", "model": "gpt-4o-mini"},
    "embedding": {"provider": "e5_onnx"},
}

BLOCK = {"auth": "alberto", "port": 14863}


def _write_agent(agents_dir, body: dict) -> None:
    base = {"name": "Inaki", "description": "agente de test"}
    write_agent(agents_dir, "inaki", {**base, **body})


@pytest.mark.parametrize(
    "body, expected, still_loads",
    [
        pytest.param(
            {"channels": {"telegram": {"token": "t"}}, "broadcast": BLOCK},
            "broadcast (raíz del agente)",
            True,
            id="raiz-del-agente",
        ),
        pytest.param(
            {"channels": {"telegram": {"token": "t"}, "broadcast": BLOCK}},
            "channels.broadcast",
            False,
            id="channels-broadcast",
        ),
    ],
)
def test_misplaced_block_warns(tmp_path, caplog, body, expected, still_loads):
    caplog.set_level(logging.WARNING, logger="inaki.config.loader")
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, body)

    # Desde el chequeo top-level, AMBAS ubicaciones abortan: la raíz del agente
    # es una clave desconocida y ``channels.broadcast`` un canal desconocido.
    # El aviso corre ANTES del abort: el operador lee el path válido Y el error.
    del still_loads  # el parámetro documenta la conducta vieja; hoy ninguno carga
    with pytest.raises(ConfigError):
        load_agent_config("inaki", agents_dir, dict(GLOBAL_MINIMAL))
    assert expected in caplog.text
    assert "channels.telegram.broadcast" in caplog.text, (
        f"el aviso debe nombrar el path válido; dijo: {caplog.text!r}"
    )


def test_block_in_valid_path_does_not_warn(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="inaki.config.loader")
    agents_dir = tmp_path / "agents"
    _write_agent(
        agents_dir,
        {
            "channels": {
                "telegram": {"token": "t", "broadcast": {"auth": "a", "server": {"port": 14863}}}
            }
        },
    )

    cfg = load_agent_config("inaki", agents_dir, dict(GLOBAL_MINIMAL))

    assert cfg is not None
    assert "NADIE lee" not in caplog.text


def test_without_broadcast_does_not_warn(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="inaki.config.loader")
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, {"channels": {"telegram": {"token": "t"}}})

    cfg = load_agent_config("inaki", agents_dir, dict(GLOBAL_MINIMAL))

    assert cfg is not None
    assert "NADIE lee" not in caplog.text
