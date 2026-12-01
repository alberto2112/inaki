"""El fixture ``fake_identity_gate`` cumple ``IIdentityGate`` y es configurable."""

from __future__ import annotations

from typing import Any

import pytest

from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.shared.errors import TokenInvalidoError


async def test_fake_identity_gate_resuelve_lo_registrado(fake_identity_gate: Any) -> None:
    gate: Any = fake_identity_gate
    assert isinstance(fake_identity_gate, IIdentityGate)
    assert await gate.resolver("telegram", "1") is None

    ana = UsuarioResuelto(usuario_id="ana", nombre="Ana", rol=Rol.OPERADOR, agentes=None)
    gate.registrar("telegram", "1", ana)

    assert await gate.resolver("telegram", "1") == ana
    assert gate.consultas == [("telegram", "1"), ("telegram", "1")]


async def test_fake_identity_gate_bloquea_y_canjea(fake_identity_gate: Any) -> None:
    gate: Any = fake_identity_gate
    ana = UsuarioResuelto(usuario_id="ana", nombre="Ana", rol=Rol.INVITADO, agentes=None)
    gate.registrar_token("ABCD-2345", ana)
    gate.bloquear("telegram", "9")

    assert await gate.esta_bloqueado("telegram", "9") is True
    assert await gate.esta_bloqueado("telegram", "1") is False
    assert await gate.canjear("ABCD-2345", "telegram", "1", "@ana", agent_id="inaki") == ana
    assert gate.canjes == [("ABCD-2345", "telegram", "1", "@ana", "inaki")]
    # El canje vincula la puerta.
    assert await gate.resolver("telegram", "1") == ana
    with pytest.raises(TokenInvalidoError):
        await gate.canjear("ABCD-2345", "telegram", "2", "@x", agent_id="inaki")
