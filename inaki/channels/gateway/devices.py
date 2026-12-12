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

from inaki.channels.gateway.hub import EventHub

logger = logging.getLogger(__name__)

TIMEOUTS_SECONDS: dict[str, float] = {
    "notify": 30.0,
    "get_location": 30.0,
    "send_sms": 120.0,
    "find_contact": 30.0,
}
"""Las tools de dispositivo que el servidor conoce y cuánto espera a cada una. ``send_sms``
espera más porque puede pedir confirmación humana en el teléfono."""

CALL_EVENT = "device.tool_call"

ERROR_UNAVAILABLE = "device_unavailable"
ERROR_TIMEOUT = "device_timeout"
ERROR_NOT_SHARED = "not_shared"


@dataclass(frozen=True)
class Requester:
    """El usuario que pide una llamada al teléfono de OTRO usuario."""

    id: str
    name: str


class UnknownCallError(Exception):
    """Id desconocido, vencido o de otro dispositivo. Responde ``404 llamada_desconocida``."""


class CallResolvedError(Exception):
    """La llamada ya tiene respuesta. Responde ``409 llamada_resuelta``."""


@dataclass(frozen=True)
class DeviceResponse:
    """Lo que devuelve una llamada: el resultado del teléfono o un error con clase estable.

    Los errores del teléfono (``tool_disabled``, ``permission_denied``…) y los del servidor
    (``device_unavailable``, ``device_timeout``) comparten la misma forma.
    """

    ok: bool
    result: dict[str, Any] | None = None
    error: str | None = None
    detail: str | None = None

    @classmethod
    def failure(cls, error: str, detail: str | None = None) -> DeviceResponse:
        return cls(ok=False, error=error, detail=detail)


@dataclass
class _Call:
    device_id: str
    future: asyncio.Future[DeviceResponse]
    expires: datetime


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class DeviceHub:
    def __init__(
        self,
        hub: EventHub,
        *,
        clock: Callable[[], datetime] | None = None,
        timeouts: dict[str, float] | None = None,
    ) -> None:
        self._hub = hub
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._timeouts = dict(timeouts or TIMEOUTS_SECONDS)
        self._announced: dict[str, frozenset[str]] = {}
        self._shared: set[str] = set()
        self._calls: dict[str, _Call] = {}

    # --- anuncio ------------------------------------------------------------------

    def announce(self, device_id: str, tools: Iterable[str], *, shared: bool = False) -> list[str]:
        """Guarda el conjunto habilitado del dispositivo y si lo comparte (pisa lo anterior).

        Devuelve los nombres aceptados, ordenados; los desconocidos se ignoran.
        """
        accepted = sorted({t for t in tools if t in self._timeouts})
        self._announced[device_id] = frozenset(accepted)
        if shared:
            self._shared.add(device_id)
        else:
            self._shared.discard(device_id)
        logger.info(
            "Gateway: el dispositivo %s anunció %d tools (compartidas: %s).",
            device_id,
            len(accepted),
            "sí" if shared else "no",
        )
        return accepted

    def shared(self, device_id: str) -> bool:
        return device_id in self._shared

    def announced(self, device_id: str) -> frozenset[str]:
        return self._announced.get(device_id, frozenset())

    def target(self, user_id: str, tool: str, *, shared: bool = False) -> str | None:
        """El dispositivo del usuario con ``tool`` anunciada y flujo abierto más reciente.

        Con ``compartido`` solo cuenta un dispositivo que comparte sus tools.
        """
        for device_id in self._hub.connected_devices(user_id):
            if tool in self.announced(device_id) and (not shared or self.shared(device_id)):
                return device_id
        return None

    # --- llamada ------------------------------------------------------------------

    async def call_device(
        self,
        user_id: str,
        tool: str,
        args: dict[str, Any],
        *,
        requester: Requester | None = None,
    ) -> DeviceResponse:
        """Manda la llamada al dispositivo destino y espera su respuesta o el timeout.

        ``solicitante`` marca una llamada pedida por otro usuario: solo llega a un
        dispositivo que comparte, y el evento lleva ``requested_by``.
        """
        if tool not in self._timeouts:
            raise ValueError(f"Tool de dispositivo desconocida: {tool!r}")
        device_id = self.target(user_id, tool, shared=requester is not None)
        if device_id is None:
            if requester is not None and self.target(user_id, tool) is not None:
                return DeviceResponse.failure(
                    ERROR_NOT_SHARED,
                    f"This user's phone has '{tool}' enabled but does not share its device "
                    "tools with operators. Only the owner can turn sharing on in the app.",
                )
            if requester is not None:
                return DeviceResponse.failure(
                    ERROR_UNAVAILABLE,
                    f"No phone of this user is connected with '{tool}' enabled right now.",
                )
            return DeviceResponse.failure(
                ERROR_UNAVAILABLE,
                f"No connected phone of this user has '{tool}' enabled. This is about the "
                "phone of the user in this conversation; to reach another user's phone pass "
                "'owner' (operators only, and only if that user shares their device tools).",
            )
        event: dict[str, Any] = {"tool": tool, "args": args}
        if requester is not None:
            event["requested_by"] = {"id": requester.id, "name": requester.name}
        wait = self._timeouts[tool]
        call_id = secrets.token_urlsafe(16)
        expires = self._clock() + timedelta(seconds=wait)
        future: asyncio.Future[DeviceResponse] = asyncio.get_running_loop().create_future()
        self._calls[call_id] = _Call(device_id, future, expires)
        start = time.monotonic()
        try:
            delivered = self._hub.publish_to_device(
                user_id,
                device_id,
                CALL_EVENT,
                {"call_id": call_id, **event, "expira": _iso(expires)},
            )
            if not delivered:
                # El flujo se cerró entre elegir el destino y publicar.
                return DeviceResponse.failure(
                    ERROR_UNAVAILABLE, "The device disconnected before the call was sent."
                )
            try:
                response = await asyncio.wait_for(asyncio.shield(future), timeout=wait)
            except TimeoutError:
                # La respuesta pudo llegar en el mismo tick del timeout: el dispositivo ya
                # recibió 204, así que vale más que un ``device_timeout``.
                if future.done() and not future.cancelled():
                    response = future.result()
                else:
                    response = DeviceResponse.failure(
                        ERROR_TIMEOUT, f"The device did not answer within {wait:g} s."
                    )
            logger.info(
                "Gateway: tool de dispositivo %s en %s → %s (%.1f s).",
                tool,
                device_id,
                "ok" if response.ok else response.error,
                time.monotonic() - start,
            )
            return response
        finally:
            # Sin respuesta (timeout, cancelación): se olvida y una respuesta tardía es 404.
            # Con respuesta: queda hasta ``expira`` para contestar 409 a un duplicado.
            if not future.done():
                future.cancel()
                self._calls.pop(call_id, None)
            self._purge()

    def resolver(self, device_id: str, call_id: str, response: DeviceResponse) -> None:
        """Entrega la respuesta del dispositivo a la llamada que la espera."""
        self._purge()
        call = self._calls.get(call_id)
        if call is None or call.device_id != device_id:
            raise UnknownCallError(call_id)
        if call.future.done():
            raise CallResolvedError(call_id)
        if call.expires <= self._clock():
            raise UnknownCallError(call_id)
        call.future.set_result(response)

    def in_flight(self) -> int:
        """Llamadas registradas (pendientes o resueltas que aún no vencieron)."""
        return len(self._calls)

    def _purge(self) -> None:
        now_ts = self._clock()
        for call_id, call in list(self._calls.items()):
            if call.future.done() and call.expires <= now_ts:
                del self._calls[call_id]
