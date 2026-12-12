"""Central de tools de dispositivo: qué anuncia cada teléfono y las llamadas en vuelo.

La app anuncia su conjunto COMPLETO de tools habilitadas (``PUT /v1/device/tools``) y el
servidor lo guarda por ``device_id``, pisando lo anterior. Cuando el agente llama una tool
de dispositivo, la central elige el destino (el dispositivo del usuario con la tool
anunciada y flujo SSE abierto que se conectó más recientemente), le manda un
``device.tool_call`` SOLO a él y espera su respuesta (``POST /v1/device/tool-calls/{id}``)
hasta el timeout de la tool.

Un dispositivo puede COMPARTIR sus tools con los operadores (``shared_with_operators`` en
el anuncio). Una llamada pedida por otro usuario (``solicitante``) solo llega a un
dispositivo que comparte, y el evento lleva ``requested_by`` para que el teléfono muestre
quién la pidió. Quién puede pedirla (solo operadores) lo decide la tool, no la central.

Lo anunciado vive en memoria: la app lo reenvía en cada (re)conexión del SSE, y sin flujo
abierto un dispositivo nunca es destino. Las políticas (solo contactos, confirmación) las
aplica el teléfono al ejecutar; el servidor no las replica.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from inaki.channels.gateway.hub import HubEventos

logger = logging.getLogger(__name__)

TIMEOUTS_SEGUNDOS: dict[str, float] = {
    "notify": 30.0,
    "get_location": 30.0,
    "send_sms": 120.0,
    "find_contact": 30.0,
}
"""Las tools de dispositivo que el servidor conoce y cuánto espera a cada una. ``send_sms``
espera más porque puede pedir confirmación humana en el teléfono."""

EVENTO_LLAMADA = "device.tool_call"

ERROR_NO_DISPONIBLE = "device_unavailable"
ERROR_TIMEOUT = "device_timeout"
ERROR_NO_COMPARTIDO = "not_shared"


@dataclass(frozen=True)
class Solicitante:
    """El usuario que pide una llamada al teléfono de OTRO usuario."""

    id: str
    nombre: str


class LlamadaDesconocidaError(Exception):
    """Id desconocido, vencido o de otro dispositivo. Responde ``404 llamada_desconocida``."""


class LlamadaResueltaError(Exception):
    """La llamada ya tiene respuesta. Responde ``409 llamada_resuelta``."""


@dataclass(frozen=True)
class RespuestaDeDispositivo:
    """Lo que devuelve una llamada: el resultado del teléfono o un error con clase estable.

    Los errores del teléfono (``tool_disabled``, ``permission_denied``…) y los del servidor
    (``device_unavailable``, ``device_timeout``) comparten la misma forma.
    """

    ok: bool
    resultado: dict[str, Any] | None = None
    error: str | None = None
    detalle: str | None = None

    @classmethod
    def fallo(cls, error: str, detalle: str | None = None) -> RespuestaDeDispositivo:
        return cls(ok=False, error=error, detalle=detalle)


@dataclass
class _Llamada:
    device_id: str
    futuro: asyncio.Future[RespuestaDeDispositivo]
    expira: datetime


def _iso(momento: datetime) -> str:
    return momento.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class CentralDeDispositivos:
    def __init__(
        self,
        hub: HubEventos,
        *,
        reloj: Callable[[], datetime] | None = None,
        timeouts: dict[str, float] | None = None,
    ) -> None:
        self._hub = hub
        self._reloj = reloj or (lambda: datetime.now(timezone.utc))
        self._timeouts = dict(timeouts or TIMEOUTS_SEGUNDOS)
        self._anunciadas: dict[str, frozenset[str]] = {}
        self._compartidos: set[str] = set()
        self._llamadas: dict[str, _Llamada] = {}

    # --- anuncio ------------------------------------------------------------------

    def anunciar(
        self, device_id: str, tools: Iterable[str], *, compartido: bool = False
    ) -> list[str]:
        """Guarda el conjunto habilitado del dispositivo y si lo comparte (pisa lo anterior).

        Devuelve los nombres aceptados, ordenados; los desconocidos se ignoran.
        """
        aceptadas = sorted({t for t in tools if t in self._timeouts})
        self._anunciadas[device_id] = frozenset(aceptadas)
        if compartido:
            self._compartidos.add(device_id)
        else:
            self._compartidos.discard(device_id)
        logger.info(
            "Gateway: el dispositivo %s anunció %d tools (compartidas: %s).",
            device_id,
            len(aceptadas),
            "sí" if compartido else "no",
        )
        return aceptadas

    def compartido(self, device_id: str) -> bool:
        return device_id in self._compartidos

    def anunciadas(self, device_id: str) -> frozenset[str]:
        return self._anunciadas.get(device_id, frozenset())

    def destino(self, usuario_id: str, tool: str, *, compartido: bool = False) -> str | None:
        """El dispositivo del usuario con ``tool`` anunciada y flujo abierto más reciente.

        Con ``compartido`` solo cuenta un dispositivo que comparte sus tools.
        """
        for device_id in self._hub.dispositivos_conectados(usuario_id):
            if tool in self.anunciadas(device_id) and (
                not compartido or self.compartido(device_id)
            ):
                return device_id
        return None

    # --- llamada ------------------------------------------------------------------

    async def llamar(
        self,
        usuario_id: str,
        tool: str,
        args: dict[str, Any],
        *,
        solicitante: Solicitante | None = None,
    ) -> RespuestaDeDispositivo:
        """Manda la llamada al dispositivo destino y espera su respuesta o el timeout.

        ``solicitante`` marca una llamada pedida por otro usuario: solo llega a un
        dispositivo que comparte, y el evento lleva ``requested_by``.
        """
        if tool not in self._timeouts:
            raise ValueError(f"Tool de dispositivo desconocida: {tool!r}")
        device_id = self.destino(usuario_id, tool, compartido=solicitante is not None)
        if device_id is None:
            if solicitante is not None and self.destino(usuario_id, tool) is not None:
                return RespuestaDeDispositivo.fallo(
                    ERROR_NO_COMPARTIDO,
                    f"This user's phone has '{tool}' enabled but does not share its device "
                    "tools with operators. Only the owner can turn sharing on in the app.",
                )
            if solicitante is not None:
                return RespuestaDeDispositivo.fallo(
                    ERROR_NO_DISPONIBLE,
                    f"No phone of this user is connected with '{tool}' enabled right now.",
                )
            return RespuestaDeDispositivo.fallo(
                ERROR_NO_DISPONIBLE,
                f"No connected phone of this user has '{tool}' enabled. This is about the "
                "phone of the user in this conversation; to reach another user's phone pass "
                "'owner' (operators only, and only if that user shares their device tools).",
            )
        evento: dict[str, Any] = {"tool": tool, "args": args}
        if solicitante is not None:
            evento["requested_by"] = {"id": solicitante.id, "name": solicitante.nombre}
        espera = self._timeouts[tool]
        call_id = secrets.token_urlsafe(16)
        expira = self._reloj() + timedelta(seconds=espera)
        futuro: asyncio.Future[RespuestaDeDispositivo] = asyncio.get_running_loop().create_future()
        self._llamadas[call_id] = _Llamada(device_id, futuro, expira)
        inicio = time.monotonic()
        try:
            entregados = self._hub.publicar_a_dispositivo(
                usuario_id,
                device_id,
                EVENTO_LLAMADA,
                {"call_id": call_id, **evento, "expira": _iso(expira)},
            )
            if not entregados:
                # El flujo se cerró entre elegir el destino y publicar.
                return RespuestaDeDispositivo.fallo(
                    ERROR_NO_DISPONIBLE, "The device disconnected before the call was sent."
                )
            try:
                respuesta = await asyncio.wait_for(asyncio.shield(futuro), timeout=espera)
            except TimeoutError:
                # La respuesta pudo llegar en el mismo tick del timeout: el dispositivo ya
                # recibió 204, así que vale más que un ``device_timeout``.
                if futuro.done() and not futuro.cancelled():
                    respuesta = futuro.result()
                else:
                    respuesta = RespuestaDeDispositivo.fallo(
                        ERROR_TIMEOUT, f"The device did not answer within {espera:g} s."
                    )
            logger.info(
                "Gateway: tool de dispositivo %s en %s → %s (%.1f s).",
                tool,
                device_id,
                "ok" if respuesta.ok else respuesta.error,
                time.monotonic() - inicio,
            )
            return respuesta
        finally:
            # Sin respuesta (timeout, cancelación): se olvida y una respuesta tardía es 404.
            # Con respuesta: queda hasta ``expira`` para contestar 409 a un duplicado.
            if not futuro.done():
                futuro.cancel()
                self._llamadas.pop(call_id, None)
            self._purgar()

    def resolver(self, device_id: str, call_id: str, respuesta: RespuestaDeDispositivo) -> None:
        """Entrega la respuesta del dispositivo a la llamada que la espera."""
        self._purgar()
        llamada = self._llamadas.get(call_id)
        if llamada is None or llamada.device_id != device_id:
            raise LlamadaDesconocidaError(call_id)
        if llamada.futuro.done():
            raise LlamadaResueltaError(call_id)
        if llamada.expira <= self._reloj():
            raise LlamadaDesconocidaError(call_id)
        llamada.futuro.set_result(respuesta)

    def en_vuelo(self) -> int:
        """Llamadas registradas (pendientes o resueltas que aún no vencieron)."""
        return len(self._llamadas)

    def _purgar(self) -> None:
        ahora = self._reloj()
        for call_id, llamada in list(self._llamadas.items()):
            if llamada.futuro.done() and llamada.expira <= ahora:
                del self._llamadas[call_id]
