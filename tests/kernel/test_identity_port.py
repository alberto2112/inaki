"""Los ports de identidad son implementables por fakes estructurales."""

from __future__ import annotations

from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.kernel.ports.identity_port import IIdentityGate, IReetiquetadorDeIdentidad
from inaki.shared.identity import IdentityScope


class _SoloResolver:
    async def resolver(self, canal: str, id_externo: str) -> UsuarioResuelto | None:
        return UsuarioResuelto(usuario_id="ana", nombre="Ana", rol=Rol.INVITADO)


class _Gate(_SoloResolver):
    async def esta_bloqueado(self, canal: str, id_externo: str) -> bool:
        return False

    async def canjear(
        self, token: str, canal: str, id_externo: str, etiqueta: str, *, agent_id: str
    ) -> UsuarioResuelto:
        return UsuarioResuelto(usuario_id="ana", nombre="Ana", rol=Rol.INVITADO)


class _Reetiquetador:
    async def reetiquetar(
        self, agent_id: str, origen: IdentityScope, destino: IdentityScope
    ) -> int:
        return 0


def test_protocolos_runtime_checkable_o_fake_conforme() -> None:
    assert isinstance(_Gate(), IIdentityGate)
    assert isinstance(_Reetiquetador(), IReetiquetadorDeIdentidad)


def test_el_gate_exige_bloqueo_y_canje_ademas_de_resolver() -> None:
    assert not isinstance(_SoloResolver(), IIdentityGate)
