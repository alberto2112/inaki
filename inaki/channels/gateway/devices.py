"""Central de tools de dispositivo: qué otorga cada teléfono a cada agente y las llamadas
en vuelo.

La app otorga cada tool a UN agente (``PUT /v1/device/agent-tools``): manda su conjunto
COMPLETO por agente y el servidor lo guarda por ``(device_id, agent_id)``, pisando todo lo
anterior de ese dispositivo. Cuando un agente llama una tool de dispositivo, la central
elige el destino (el dispositivo del usuario que otorgó esa tool A ESE AGENTE, con flujo
SSE abierto, conectado más recientemente), le manda un ``device.tool_call`` SOLO a él y
espera su respuesta (``POST /v1/device/tool-calls/{id}``) hasta el timeout de la tool. Sin
destino, la llamada no sale: ``not_granted`` si algún dispositivo del usuario está
conectado pero ninguno la otorgó a ese agente, ``device_unavailable`` si no hay ninguno.

Un dispositivo puede COMPARTIR con los operadores las tools que otorgó a un agente
(``shared_with_operators`` de ese agente en el anuncio). Una llamada pedida por otro
usuario (``solicitante``) solo llega a un dispositivo que la otorgó a ese agente Y la
comparte, y el evento lleva ``requested_by`` para que el teléfono muestre quién la pidió.
Quién puede pedirla (solo operadores) lo decide la tool, no la central.

Lo anunciado vive en memoria: la app lo reenvía en cada (re)conexión del SSE, y sin flujo
abierto un dispositivo nunca es destino. Las políticas (solo contactos, confirmación) las
aplica el teléfono al ejecutar; el servidor no las replica.

Una llamada de ``CANCELLABLE_TOOLS`` que se corta sin respuesta (un /stop, el timeout) manda
``device.tool_cancel`` al dispositivo, para que no siga con lo que ya nadie espera. Si en ese
momento no tiene flujo abierto, el aviso se pierde y vale el límite que aplica él.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from inaki.channels.gateway.hub import EventHub

logger = logging.getLogger(__name__)

COMPUTER_CONFIRM_SECONDS = 120.0
"""Lo que tiene la persona para contestar si un comando se ejecuta en su ordenador."""

COMPUTER_MARGIN_SECONDS = 10.0
"""Lo que se espera de más a un comando, para arrancarlo, cortarlo y que llegue la respuesta."""

TIMEOUTS_SECONDS: dict[str, float] = {
    "notify": 30.0,
    "get_location": 30.0,
    "send_sms": 120.0,
    "listen_sms": 120.0,
    "find_contact": 30.0,
    "take_photo": 120.0,
    "take_screenshot": 120.0,
    "run_on_user_computer": COMPUTER_CONFIRM_SECONDS + COMPUTER_MARGIN_SECONDS,
}
"""Las tools de dispositivo que el servidor conoce y cuánto espera a cada una. ``send_sms``,
``listen_sms`` y las capturas esperan más porque pueden pedir confirmación humana en el teléfono.
A ``run_on_user_computer`` la tool le suma lo que dure el comando (``wait`` de ``call_device``)."""

CAPTURE_TOOLS = frozenset({"take_photo", "take_screenshot"})
"""Las tools cuya respuesta es una imagen: las únicas que la admiten."""

COMPUTER_TOOLS = frozenset({"run_on_user_computer"})
"""Las que ofrece un ordenador y no un teléfono: los errores lo nombran así."""

CANCELLABLE_TOOLS = frozenset({"run_on_user_computer"})
"""Las que el dispositivo puede cortar a mitad. Las demás no: un ``send_sms`` a medias es peor."""

CALL_EVENT = "device.tool_call"
CANCEL_EVENT = "device.tool_cancel"

ERROR_UNAVAILABLE = "device_unavailable"
ERROR_TIMEOUT = "device_timeout"
ERROR_NOT_SHARED = "not_shared"
ERROR_NOT_GRANTED = "not_granted"


@dataclass(frozen=True)
class AgentRef:
    """El agente que pide la llamada: viaja en el evento para que el teléfono aplique los
    permisos de ESE agente y muestre quién la pide."""

    id: str
    name: str


@dataclass(frozen=True)
class AgentGrant:
    """Lo que un dispositivo otorga a un agente: las tools y si las comparte con los
    operadores."""

    tools: frozenset[str]
    shared: bool = False


@dataclass(frozen=True)
class Announcement:
    """Lo que quedó de un anuncio: lo aceptado por agente (sin los agentes que se quedaron
    sin ninguna tool) y las tools desconocidas que se ignoraron, por agente."""

    accepted: dict[str, AgentGrant]
    ignored_tools: dict[str, list[str]]


@dataclass(frozen=True)
class Requester:
    """El usuario que pide una llamada al teléfono de OTRO usuario."""

    id: str
    name: str


class UnknownCallError(Exception):
    """Id desconocido, vencido o de otro dispositivo. Responde ``404 llamada_desconocida``."""


class NotACaptureError(Exception):
    """La llamada es de una tool que no contesta con una imagen. Responde ``422``."""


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
    image: bytes | None = None

    @classmethod
    def failure(cls, error: str, detail: str | None = None) -> DeviceResponse:
        return cls(ok=False, error=error, detail=detail)


@dataclass
class _Call:
    device_id: str
    tool: str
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
        self._grants: dict[str, dict[str, AgentGrant]] = {}
        self._calls: dict[str, _Call] = {}

    # --- anuncio ------------------------------------------------------------------

    def announce(self, device_id: str, agents: Mapping[str, AgentGrant]) -> Announcement:
        """Guarda lo que el dispositivo otorga a cada agente, pisando TODO lo anterior.

        Las tools desconocidas se ignoran; un agente que se queda sin ninguna no se guarda.
        Qué agentes puede otorgar el usuario lo filtra la ruta, antes de llegar acá.
        """
        accepted: dict[str, AgentGrant] = {}
        ignored: dict[str, list[str]] = {}
        for agent_id, grant in agents.items():
            known = frozenset(t for t in grant.tools if t in self._timeouts)
            unknown = sorted(set(grant.tools) - known)
            if unknown:
                ignored[agent_id] = unknown
            if known:
                accepted[agent_id] = AgentGrant(known, grant.shared)
        self._grants[device_id] = accepted
        logger.info(
            "Gateway: el dispositivo %s otorgó tools a %d agentes (%s).",
            device_id,
            len(accepted),
            ", ".join(
                f"{a}: {len(g.tools)}{' compartidas' if g.shared else ''}"
                for a, g in sorted(accepted.items())
            )
            or "ninguno",
        )
        return Announcement(accepted, ignored)

    def clear(self, device_id: str) -> None:
        """Borra todo lo que el dispositivo otorgó (el anuncio plano retirado lo usa)."""
        self._grants.pop(device_id, None)

    def granted(self, device_id: str, agent_id: str) -> frozenset[str]:
        grant = self._grants.get(device_id, {}).get(agent_id)
        return grant.tools if grant else frozenset()

    def shared(self, device_id: str, agent_id: str) -> bool:
        grant = self._grants.get(device_id, {}).get(agent_id)
        return grant.shared if grant else False

    def target(self, user_id: str, agent_id: str, tool: str, *, shared: bool = False) -> str | None:
        """El dispositivo del usuario con flujo abierto más reciente que otorgó ``tool`` a
        ``agent_id``. Con ``shared`` solo cuenta uno que además la comparte."""
        for device_id in self._hub.connected_devices(user_id):
            if tool in self.granted(device_id, agent_id) and (
                not shared or self.shared(device_id, agent_id)
            ):
                return device_id
        return None

    def reachable(self, user_id: str, agent_id: str, tool: str) -> bool:
        """Si ``agent_id`` puede usar ``tool`` en un turno de ``user_id`` ahora mismo.

        Sí cuando un teléfono conectado del usuario se la otorgó, o cuando el de OTRO
        usuario se la otorgó y la comparte (el camino de ``owner``; si quien pide no es
        operador, la ejecución contesta ``not_operator``). Solo decide qué ve el modelo:
        ``call_device`` vuelve a chequear todo al llamar.
        """
        if self.target(user_id, agent_id, tool) is not None:
            return True
        return any(
            owner != user_id
            and tool in self.granted(device_id, agent_id)
            and self.shared(device_id, agent_id)
            for device_id, owner in self._hub.connected_device_owners().items()
        )

    # --- llamada ------------------------------------------------------------------

    async def call_device(
        self,
        user_id: str,
        agent: AgentRef,
        tool: str,
        args: dict[str, Any],
        *,
        requester: Requester | None = None,
        wait: float | None = None,
    ) -> DeviceResponse:
        """Manda la llamada de ``agent`` al dispositivo destino y espera su respuesta o el
        timeout.

        ``requester`` marca una llamada pedida por otro usuario: solo llega a un
        dispositivo que comparte las tools de ese agente, y el evento lleva
        ``requested_by``. ``wait`` reemplaza el timeout de la tool en esta llamada.
        """
        if tool not in self._timeouts:
            raise ValueError(f"Tool de dispositivo desconocida: {tool!r}")
        device_id = self.target(user_id, agent.id, tool, shared=requester is not None)
        if device_id is None:
            return self._no_target(user_id, agent, tool, requester)
        event: dict[str, Any] = {
            "tool": tool,
            "args": args,
            "agent": {"id": agent.id, "name": agent.name},
        }
        if requester is not None:
            event["requested_by"] = {"id": requester.id, "name": requester.name}
        if wait is None:
            wait = self._timeouts[tool]
        call_id = secrets.token_urlsafe(16)
        expires = self._clock() + timedelta(seconds=wait)
        future: asyncio.Future[DeviceResponse] = asyncio.get_running_loop().create_future()
        self._calls[call_id] = _Call(device_id, tool, future, expires)
        start = time.monotonic()
        try:
            delivered = self._hub.publish_to_device(
                user_id,
                device_id,
                CALL_EVENT,
                {"call_id": call_id, **event, "expires_at": _iso(expires)},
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
            # Con respuesta: queda hasta ``expires_at`` para contestar 409 a un duplicado.
            if not future.done():
                future.cancel()
                self._calls.pop(call_id, None)
                if tool in CANCELLABLE_TOOLS:
                    self._hub.publish_to_device(
                        user_id, device_id, CANCEL_EVENT, {"call_id": call_id}
                    )
            self._purge()

    def _no_target(
        self, user_id: str, agent: AgentRef, tool: str, requester: Requester | None
    ) -> DeviceResponse:
        """Por qué no hay destino: sin compartir, sin otorgar o sin teléfono conectado."""
        if tool in COMPUTER_TOOLS:
            return self._no_computer(user_id, agent, tool)
        if requester is not None and self.target(user_id, agent.id, tool) is not None:
            return DeviceResponse.failure(
                ERROR_NOT_SHARED,
                f"This user's phone lets the agent '{agent.name}' use '{tool}' but does not "
                "share it with operators. Only the owner can turn sharing on for this agent "
                "in the app.",
            )
        if self._hub.connected_devices(user_id):
            whose = "This user's phone" if requester is not None else "The user's phone"
            return DeviceResponse.failure(
                ERROR_NOT_GRANTED,
                f"{whose} is connected but does not let the agent '{agent.name}' use "
                f"'{tool}'. Only the owner of the phone can enable it for this agent in the "
                "Inaki app; do not retry.",
            )
        if requester is not None:
            return DeviceResponse.failure(
                ERROR_UNAVAILABLE, "No phone of this user is connected right now."
            )
        return DeviceResponse.failure(
            ERROR_UNAVAILABLE,
            "No phone of this user is connected right now. This is about the phone of the "
            "user in this conversation; to reach another user's phone pass 'owner' "
            "(operators only, and only if that user shares their device tools with this "
            "agent).",
        )

    def _no_computer(self, user_id: str, agent: AgentRef, tool: str) -> DeviceResponse:
        """Lo mismo para las tools de ordenador. No se sabe qué es cada dispositivo conectado,
        así que no se afirma que haya un ordenador."""
        if self._hub.connected_devices(user_id):
            return DeviceResponse.failure(
                ERROR_NOT_GRANTED,
                f"No connected computer of the user lets the agent '{agent.name}' use '{tool}'. "
                "Only the user can enable it for this agent, in the Inaki desktop app of that "
                "computer, and the app must be open; do not retry.",
            )
        return DeviceResponse.failure(
            ERROR_UNAVAILABLE,
            "No computer of this user is connected right now: the Inaki desktop app must be open.",
        )

    def resolver(self, device_id: str, call_id: str, response: DeviceResponse) -> None:
        """Entrega la respuesta del dispositivo a la llamada que la espera."""
        self._open_call(device_id, call_id).future.set_result(response)

    def expects_image(self, device_id: str, call_id: str) -> None:
        """Comprueba, ANTES de leer el cuerpo, que la llamada sigue abierta y admite imagen."""
        if self._open_call(device_id, call_id).tool not in CAPTURE_TOOLS:
            raise NotACaptureError(call_id)

    def _open_call(self, device_id: str, call_id: str) -> _Call:
        self._purge()
        call = self._calls.get(call_id)
        if call is None or call.device_id != device_id:
            raise UnknownCallError(call_id)
        if call.future.done():
            raise CallResolvedError(call_id)
        if call.expires <= self._clock():
            raise UnknownCallError(call_id)
        return call

    def in_flight(self) -> int:
        """Llamadas registradas (pendientes o resueltas que aún no vencieron)."""
        return len(self._calls)

    def _purge(self) -> None:
        now_ts = self._clock()
        for call_id, call in list(self._calls.items()):
            if call.future.done() and call.expires <= now_ts:
                del self._calls[call_id]
