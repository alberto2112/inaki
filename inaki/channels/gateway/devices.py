"""Central de tools de dispositivo: qué declaró y otorgó cada uno, y las llamadas en vuelo.

La app manda una foto COMPLETA (``PUT /v1/device/toolset``): la definición de sus tools y a qué
agente otorga cada una. La central la guarda por dispositivo, pisando la anterior, en memoria y
en ``gateway.db``. Cuando un agente llama una tool, ``device_tools`` ya eligió el dispositivo
entre los del turno (``turn_devices``); la central vuelve a comprobar que esté conectado y que
se la otorgue A ESE AGENTE, le manda un ``device.tool_call`` SOLO a él y espera su respuesta
(``POST /v1/device/tool-calls/{id}``) hasta el plazo que declaró la tool. Si no puede salir:
``not_granted`` o ``device_unavailable``.

Un dispositivo puede COMPARTIR con los operadores las tools que otorgó a un agente
(``shared_with_operators`` de ese agente). Una llamada pedida por otro usuario (``requester``)
solo llega a un dispositivo que la otorgó a ese agente, la comparte y la declaró ``shareable``,
y el evento lleva ``requested_by`` para que el dispositivo muestre quién la pidió. Quién puede
pedirla (solo operadores) lo decide la tool, no la central.

Las políticas (solo contactos, confirmación) las aplica el dispositivo al ejecutar; el servidor
no las replica. Lo mismo los argumentos: viajan como los mandó el modelo.

Una llamada de una tool ``interruptible`` que se corta sin respuesta (un /stop, el plazo) manda
``device.tool_cancel`` al dispositivo, para que no siga con lo que ya nadie espera. Si en ese
momento no tiene flujo abierto, el aviso se pierde y vale el límite que aplica él.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.toolsets import ToolDeclaration, Toolset

logger = logging.getLogger(__name__)

CALL_EVENT = "device.tool_call"
CANCEL_EVENT = "device.tool_cancel"

ERROR_UNAVAILABLE = "device_unavailable"
ERROR_TIMEOUT = "device_timeout"
ERROR_NOT_SHARED = "not_shared"
ERROR_NOT_GRANTED = "not_granted"


@dataclass(frozen=True)
class AgentRef:
    """El agente que pide la llamada: viaja en el evento para que el dispositivo aplique los
    permisos de ESE agente y muestre quién la pide."""

    id: str
    name: str


@dataclass(frozen=True)
class AnnouncedDevice:
    """Un dispositivo y lo último que anunció."""

    device_id: str
    user_id: str
    name: str
    toolset: Toolset


class ToolsetStore(Protocol):
    """Donde sobrevive lo anunciado a un reinicio (``SqliteDevices``)."""

    async def save_toolset(self, device_id: str, user_id: str, name: str, toolset: str) -> None: ...

    async def delete_toolset(self, device_id: str) -> None: ...

    async def load_toolsets(self) -> list[tuple[str, str, str, str]]: ...


@dataclass(frozen=True)
class Requester:
    """El usuario que pide una llamada al dispositivo de OTRO usuario."""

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
    """Lo que devuelve una llamada: el resultado del dispositivo o un error con clase estable.

    Los errores del dispositivo (``tool_disabled``, ``permission_denied``…) y los del servidor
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
    tool: ToolDeclaration
    future: asyncio.Future[DeviceResponse]
    expires: datetime


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class DeviceHub:
    def __init__(
        self,
        hub: EventHub,
        *,
        clock: Callable[[], datetime] | None = None,
        store: ToolsetStore | None = None,
    ) -> None:
        self._hub = hub
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._store = store
        self._announced: dict[str, AnnouncedDevice] = {}
        self._calls: dict[str, _Call] = {}
        self._writing = asyncio.Lock()
        """Dos anuncios del mismo dispositivo: lo guardado y lo de memoria quedan iguales."""

    # --- anuncio ------------------------------------------------------------------

    async def load(self) -> None:
        """Lee lo guardado: el canal lo llama al arrancar."""
        if self._store is None:
            return
        for device_id, user_id, name, text in await self._store.load_toolsets():
            try:
                toolset = Toolset.from_json(json.loads(text))
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                # Su app vuelve a anunciar al conectarse: no vale tumbar el arranque.
                logger.warning(
                    "Gateway: el anuncio guardado de %s no se pudo leer (%s)",
                    device_id,
                    type(exc).__name__,
                )
                continue
            self._announced[device_id] = AnnouncedDevice(device_id, user_id, name, toolset)

    async def announce(self, device: AnnouncedDevice) -> bool:
        """Guarda lo que declara y otorga el dispositivo, pisando TODO lo anterior.

        ``False`` = se lo quitó mientras lo pedía, y no se guarda nada.

        Qué agentes puede otorgar el usuario y qué nombres no puede usar lo filtra la ruta,
        antes de llegar acá.
        """
        async with self._writing:
            if self._hub.is_removed(device.device_id):
                return False
            if self._store is not None:
                await self._store.save_toolset(
                    device.device_id,
                    device.user_id,
                    device.name,
                    json.dumps(device.toolset.to_json()),
                )
            self._announced[device.device_id] = device
        logger.info(
            "Gateway: el dispositivo %s declaró %d tools y las otorgó a %d agentes (%s).",
            device.device_id,
            len(device.toolset.tools),
            len(device.toolset.grants),
            ", ".join(
                f"{a}: {len(g.tools)}{' compartidas' if g.shared else ''}"
                for a, g in sorted(device.toolset.grants.items())
            )
            or "ninguno",
        )
        return True

    async def clear(self, device_id: str) -> None:
        """Olvida todo lo que el dispositivo anunció (un anuncio retirado, un vínculo roto)."""
        async with self._writing:
            if self._store is not None:
                await self._store.delete_toolset(device_id)
            self._announced.pop(device_id, None)

    async def remove(self, user_id: str, device_id: str) -> None:
        """Corta todo lo del dispositivo que su usuario quitó: llamadas en curso, flujo y anuncio."""
        for call_id, call in self._calls.items():
            if call.device_id != device_id or call.future.done():
                continue
            if call.tool.interruptible:
                self._hub.publish_to_device(user_id, device_id, CANCEL_EVENT, {"call_id": call_id})
            call.future.set_result(
                DeviceResponse.failure(ERROR_UNAVAILABLE, "The user removed this device.")
            )
        self._hub.close_device(user_id, device_id)
        await self.clear(device_id)

    # --- consulta -----------------------------------------------------------------

    def announced(self, device_id: str) -> AnnouncedDevice | None:
        return self._announced.get(device_id)

    def announced_by(self, user_id: str) -> list[AnnouncedDevice]:
        """Los del usuario, conectados o no."""
        return [d for d in self._announced.values() if d.user_id == user_id]

    def connected(self, user_id: str) -> list[str]:
        """Los conectados del usuario, del más reciente al más viejo."""
        return self._hub.connected_devices(user_id)

    def granted(self, device_id: str, agent_id: str, tool: str) -> ToolDeclaration | None:
        """Lo que el dispositivo declaró de ``tool``, si se la otorgó a ese agente."""
        device = self._announced.get(device_id)
        grant = device.toolset.grants.get(agent_id) if device else None
        if device is None or grant is None or tool not in grant.tools:
            return None
        return device.toolset.tools.get(tool)

    def shared(self, device_id: str, agent_id: str, tool: str) -> ToolDeclaration | None:
        """Como ``granted``, si además un operador puede usarla desde fuera."""
        declared = self.granted(device_id, agent_id, tool)
        if declared is None or not declared.shareable:
            return None
        return declared if self._announced[device_id].toolset.grants[agent_id].shared else None

    def shared_devices(self, user_id: str, agent_id: str) -> list[tuple[AnnouncedDevice, set[str]]]:
        """Los de otros usuarios que comparten algo con ese agente, conectados o no, y qué."""
        found = []
        for device in self._announced.values():
            if device.user_id == user_id:
                continue
            tools = {t for t in device.toolset.tools if self.shared(device.device_id, agent_id, t)}
            if tools:
                found.append((device, tools))
        return found

    def shared_by_others(self, user_id: str, agent_id: str) -> set[str]:
        """Los nombres de las tools que los demás comparten ahora con los operadores."""
        return {
            tool
            for device_id, owner in self._hub.connected_device_owners().items()
            if owner != user_id and (device := self._announced.get(device_id)) is not None
            for tool in device.toolset.tools
            if self.shared(device_id, agent_id, tool) is not None
        }

    # --- llamada ------------------------------------------------------------------

    async def call_device(
        self,
        user_id: str,
        agent: AgentRef,
        tool: str,
        args: dict[str, Any],
        *,
        device_id: str | None = None,
        requester: Requester | None = None,
    ) -> DeviceResponse:
        """Manda la llamada de ``agent`` al dispositivo y espera su respuesta o el plazo.

        ``device_id`` es el que eligió la tool entre los del turno. ``requester`` marca una
        llamada pedida por otro usuario, y el evento lleva ``requested_by``: solo va a un
        dispositivo que comparte esa tool con ese agente. Sin ``device_id`` es el conectado más
        reciente de los que la comparten; con él es ese o ninguno.
        """
        connected = self.connected(user_id)
        if device_id is not None:
            connected = [d for d in connected if d == device_id]
        elif requester is None:
            connected = []
        allowed = self.granted if requester is None else self.shared
        device_id, declared = next(
            ((d, found) for d in connected if (found := allowed(d, agent.id, tool))), (None, None)
        )
        if device_id is None or declared is None:
            return self._no_target(connected, agent, tool, requester)
        event: dict[str, Any] = {
            "tool": tool,
            "args": args,
            "agent": {"id": agent.id, "name": agent.name},
        }
        if requester is not None:
            event["requested_by"] = {"id": requester.id, "name": requester.name}
        wait = declared.wait(args)
        call_id = secrets.token_urlsafe(16)
        expires = self._clock() + timedelta(seconds=wait)
        future: asyncio.Future[DeviceResponse] = asyncio.get_running_loop().create_future()
        self._calls[call_id] = _Call(device_id, declared, future, expires)
        start = time.monotonic()
        try:
            delivered = self._hub.publish_to_device(
                user_id,
                device_id,
                CALL_EVENT,
                {"call_id": call_id, **event, "expires_at": iso(expires)},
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
                if declared.interruptible:
                    self._hub.publish_to_device(
                        user_id, device_id, CANCEL_EVENT, {"call_id": call_id}
                    )
            self._purge()

    def _no_target(
        self,
        connected: list[str],
        agent: AgentRef,
        tool: str,
        requester: Requester | None,
    ) -> DeviceResponse:
        """Por qué no sale: sin compartir, sin otorgar o sin conexión. ``connected``: los
        conectados entre los que podían atenderla."""
        if requester is None:
            if connected:
                return DeviceResponse.failure(
                    ERROR_NOT_GRANTED,
                    f"The device is connected but does not let the agent '{agent.name}' use "
                    f"'{tool}'. Only the user can enable it for this agent, in the Inaki app of "
                    "that device; do not retry.",
                )
            return DeviceResponse.failure(
                ERROR_UNAVAILABLE,
                "The device is not connected right now: the Inaki app must be open on it.",
            )
        if any(self.granted(d, agent.id, tool) for d in connected):
            return DeviceResponse.failure(
                ERROR_NOT_SHARED,
                f"This user's device lets the agent '{agent.name}' use '{tool}' but does not "
                "share it with operators. Only the owner can turn sharing on for this agent "
                "in the app.",
            )
        if connected:
            return DeviceResponse.failure(
                ERROR_NOT_GRANTED,
                f"This user's device is connected but does not let the agent '{agent.name}' use "
                f"'{tool}'. Only its owner can enable it for this agent in the Inaki app; do "
                "not retry.",
            )
        return DeviceResponse.failure(
            ERROR_UNAVAILABLE, "No device of this user is connected right now."
        )

    def resolver(self, device_id: str, call_id: str, response: DeviceResponse) -> None:
        """Entrega la respuesta del dispositivo a la llamada que la espera."""
        self._open_call(device_id, call_id).future.set_result(response)

    def expects_image(self, device_id: str, call_id: str) -> None:
        """Comprueba, ANTES de leer el cuerpo, que la llamada sigue abierta y admite imagen."""
        if self._open_call(device_id, call_id).tool.result != "image":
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
