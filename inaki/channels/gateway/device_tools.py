"""Las tools de dispositivo de un turno, construidas con lo que declaró cada dispositivo.

``DeviceToolSource`` es la fuente de tools por turno de UN agente (``ITurnToolSource``): mira
quién habla, qué dispositivos usa ese turno (``turn_devices``) y qué le otorgó cada uno a este
agente, y arma una ``DeviceTool`` por herramienta. El usuario sale de la identidad del turno
(``("user", <usuario_id>)``): sin usuario vinculado (un grupo, el scheduler) no hay ninguna. Un
subagente delegado recibe las suyas, o sea lo otorgado a él.

Si varios dispositivos del turno ofrecen LA MISMA definición, el agente ve una sola tool con un
argumento ``device``. Si difieren, ve una por dispositivo, con su nombre en el de la tool.

Con ``owner`` la llamada va al dispositivo de OTRO usuario, resuelto por nombre (sin mayúsculas
ni tildes) o por id. Solo un operador puede hacerlo (``not_operator``), solo en una tool
declarada ``shareable``, y solo a un dispositivo que la comparte (``not_shared``).

La definición que ve el agente la escribió SIEMPRE un dispositivo del propio usuario del turno:
la de otro sería texto ajeno dentro de las instrucciones del modelo. Por eso un operador usa la
tool compartida de otro solo si alguno de sus dispositivos declaró una con ese nombre.

La central es del canal global (pasada 5 del ensamblado) y la fuente es por agente (pasada 3),
así que la resuelve por enlace tardío (``get_central``).

Una imagen se guarda en el workspace del agente y el modelo recibe la ruta y, si el agente tiene
describer de escena, la descripción (un ``ToolResult`` es texto).
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inaki.channels.gateway.devices import (
    ERROR_NOT_GRANTED,
    ERROR_NOT_SHARED,
    ERROR_UNAVAILABLE,
    AgentRef,
    DeviceHub,
    DeviceResponse,
    Requester,
)
from inaki.channels.gateway.ports import DirectoryUser, UserDirectory
from inaki.channels.gateway.toolsets import ToolDeclaration
from inaki.channels.gateway.turn_devices import DevicesInUse, TurnDevices
from inaki.kernel.domain.identity import UserRole
from inaki.kernel.ports.tool_port import ITool, ITurnToolSource, ToolResult
from inaki.shared.channel_context import TurnScope
from inaki.shared.identity import USER_CHANNEL

logger = logging.getLogger(__name__)

DescribeImage = Callable[[bytes, str | None], Awaitable[str | None]]
"""``(imagen, pregunta) → descripción``; ``None`` si el agente no puede describirla."""

CAPTURES_DIRNAME = "device"
"""Subcarpeta del workspace del agente donde quedan las imágenes de los dispositivos."""

MAX_TOOL_NAME_CHARS = 64
MAX_SLUG_CHARS = 24

ERROR_INVALID_ARGS = "invalid_args"
ERROR_NOT_OPERATOR = "not_operator"
ERROR_UNKNOWN_OWNER = "unknown_owner"
ERROR_AMBIGUOUS_OWNER = "ambiguous_owner"

_NEVER_RETRYABLE = frozenset(
    {
        ERROR_UNAVAILABLE,
        ERROR_NOT_GRANTED,
        ERROR_NOT_SHARED,
        ERROR_INVALID_ARGS,
        ERROR_NOT_OPERATOR,
        ERROR_UNKNOWN_OWNER,
        ERROR_AMBIGUOUS_OWNER,
    }
)
"""Los errores del servidor no cambian por repetir, diga lo que diga la declaración."""

_OWNER_SCHEMA = {
    "type": "string",
    "description": (
        "Name (or user id) of ANOTHER user whose device to use. Omit it for the devices of the "
        "user in this conversation. Only operators may use it, and only if that user shares "
        "their device tools with this agent."
    ),
}

_OWNER_ERRORS = (
    "When 'owner' is used: not_operator (only operators can reach another user's device; "
    "explain that, do not guess other causes), not_shared (that user does not share their "
    "device tools with this agent), unknown_owner, ambiguous_owner (several users match: ask which one and "
    "call again with the id listed)."
)

_QUESTION_SCHEMA = {
    "type": "string",
    "description": "What you need to know from the image; it directs the description.",
}


def _normalize(name: str) -> str:
    """Sin mayúsculas, sin tildes y con los espacios colapsados: ``"  José  Pérez"`` →
    ``"jose perez"``."""
    decomposed = unicodedata.normalize("NFKD", name)
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(without_accents.casefold().split())


def _matches(users: Sequence[DirectoryUser], owner: str) -> list[DirectoryUser]:
    """Los usuarios activos cuyo id es ``owner`` o cuyo nombre coincide normalizado.

    Un id exacto gana: es la forma de desambiguar dos nombres iguales.
    """
    active = [u for u in users if u.revoked_at is None]
    by_id = [u for u in active if u.id == owner.strip()]
    if by_id:
        return by_id
    searched = _normalize(owner)
    return [u for u in active if _normalize(u.name) == searched]


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def seen_description(declared: ToolDeclaration) -> str:
    """La descripción que ve el agente: la declarada y, si se comparte, cómo usar ``owner``."""
    return f"{declared.description} {_OWNER_ERRORS}" if declared.shareable else declared.description


@dataclass(frozen=True)
class Choice:
    """Un dispositivo del turno que ofrece la tool, con el nombre por el que se elige."""

    device_id: str
    label: str


class DeviceTool(ITool):
    """Una tool declarada, para UN turno de ``user_id``."""

    def __init__(
        self,
        declared: ToolDeclaration,
        *,
        choices: Sequence[Choice],
        origin: str | None,
        user_id: str,
        agent: AgentRef,
        central: DeviceHub,
        get_directory: Callable[[], UserDirectory | None],
        workspace: str,
        describe: DescribeImage | None = None,
        only_on: str | None = None,
        name: str | None = None,
    ) -> None:
        """``choices``: los dispositivos del turno que la ofrecen; vacío si solo sirve con
        ``owner``. ``only_on`` y ``name`` distinguen dos definiciones de la misma tool."""
        self._declared = declared
        self._choices = tuple(choices)
        self._default = self._choices[0] if len(self._choices) == 1 else None
        for choice in self._choices:
            if choice.device_id == origin:
                self._default = choice
        self._user_id = user_id
        self._agent = agent
        self._central = central
        self._get_directory = get_directory
        self._workspace = workspace
        self._describe = describe
        self.name = name or declared.name
        self.description = (
            f"On the device {only_on!r}: {seen_description(declared)}"
            if only_on
            else seen_description(declared)
        )
        self.routing_keywords = declared.routing_keywords
        self.interruptible = declared.interruptible
        self.parameters_schema = self._schema()

    def _schema(self) -> dict[str, Any]:
        """Los parámetros declarados más los que pone el servidor."""
        schema = dict(self._declared.parameters)
        properties = dict(schema["properties"])
        if self._declared.result == "image":
            properties["question"] = _QUESTION_SCHEMA
        if self._declared.shareable:
            properties["owner"] = _OWNER_SCHEMA
        if len(self._choices) > 1:
            default = (
                f"Default: {self._default.label!r}, the one the user is writing from."
                if self._default
                else "Always pass it; if it is not clear which one, ask the user."
            )
            properties["device"] = {
                "type": "string",
                "enum": [choice.label for choice in self._choices],
                "description": f"Which device of the user in this conversation to use. {default}",
            }
            if self._default is None:
                schema["required"] = [*schema.get("required", []), "device"]
        schema["properties"] = properties
        return schema

    async def execute(self, **kwargs: Any) -> ToolResult:
        question, owner, device = (kwargs.pop(key, None) for key in ("question", "owner", "device"))
        if owner and not self._declared.shareable:
            return self._invalid("'owner' is not supported: only the user's own device.")
        owner_id, requester = self._user_id, None
        if _text(owner):
            resolved = await self._resolver_owner(self._user_id, owner)
            if isinstance(resolved, DeviceResponse):
                return self._failure(resolved)
            owner_id, requester = resolved
        target: Choice | None = None
        if requester is None:
            # Con el dispositivo de otro, ``device`` no dice nada: nombra los del usuario.
            chosen = self._choose(device)
            if isinstance(chosen, DeviceResponse):
                return self._failure(chosen)
            target = chosen
        response = await self._central.call_device(
            owner_id,
            self._agent,
            self._declared.name,
            kwargs,
            device_id=target.device_id if target else None,
            requester=requester,
        )
        if not response.ok:
            return self._failure(response)
        return await self._success(response, _text(question))

    def _choose(self, device: Any) -> Choice | DeviceResponse:
        """El dispositivo que pide la llamada. Un nombre que no es de los del turno es un error:
        ejecutarla en otro haría algo distinto de lo pedido."""
        if not self._choices:
            return DeviceResponse.failure(
                ERROR_UNAVAILABLE,
                "No device in use in this conversation offers this tool to you. To use another "
                "user's device pass 'owner' (operators only).",
            )
        names = ", ".join(repr(choice.label) for choice in self._choices)
        if device:
            asked = _normalize(device) if isinstance(device, str) else None
            for choice in self._choices:
                if _normalize(choice.label) == asked:
                    return choice
            return DeviceResponse.failure(
                ERROR_INVALID_ARGS, f"'device' must be one of: {names}. Nothing was done."
            )
        if self._default is None:
            return DeviceResponse.failure(
                ERROR_INVALID_ARGS, f"'device' is missing: say which one of {names}."
            )
        return self._default

    async def _resolver_owner(
        self, user: str, owner: str
    ) -> tuple[str, Requester | None] | DeviceResponse:
        """``(dueño, solicitante)`` de la llamada, o el error que corta antes de llamar.

        El solicitante es ``None`` cuando el dueño es el propio usuario del turno.
        """
        directory = self._get_directory()
        users = list(await directory.list_users()) if directory else []
        candidates = _matches(users, owner)
        if len(candidates) == 1 and candidates[0].id == user:
            return user, None
        # El rol se mira ANTES de contar nada sobre los demás: a quien no es operador ni
        # ``unknown_owner`` ni ``ambiguous_owner`` le revelan qué usuarios existen.
        who = next((u for u in users if u.id == user and u.revoked_at is None), None)
        if who is None or who.role != UserRole.OPERATOR:
            return DeviceResponse.failure(
                ERROR_NOT_OPERATOR,
                "Only operators can use another user's device; the user in this conversation "
                "is not an operator. The other user's device settings have nothing to do "
                "with it.",
            )
        if not candidates:
            return DeviceResponse.failure(
                ERROR_UNKNOWN_OWNER, f"No active user is called {owner.strip()!r}."
            )
        if len(candidates) > 1:
            items = ", ".join(f"{c.name} (id: {c.id})" for c in candidates)
            return DeviceResponse.failure(
                ERROR_AMBIGUOUS_OWNER,
                f"Several users match {owner.strip()!r}: {items}. Ask which one and pass "
                "its id as 'owner'.",
            )
        return candidates[0].id, Requester(id=who.id, name=who.name)

    async def _success(self, response: DeviceResponse, question: str | None) -> ToolResult:
        """El resultado para el modelo. Manda lo que llegó: el dispositivo de otro usuario pudo
        declarar otra cosa."""
        if response.image is None:
            if self._declared.result == "image":
                return self._failure(
                    DeviceResponse.failure("missing_image", "The device answered without an image.")
                )
            body: Any = response.result
        else:
            path = await asyncio.to_thread(self._save, response.image)
            description = await self._description(response.image, question)
            body = {"path": str(path)}
            if description:
                body["description"] = description
            else:
                body["note"] = "No description is available: you have not seen this image."
        return ToolResult(
            tool_name=self.name, output=json.dumps(body, ensure_ascii=False), success=True
        )

    def _save(self, image: bytes) -> Path:
        folder = Path(self._workspace).expanduser().resolve() / CAPTURES_DIRNAME
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        # El nombre declarado ya pasó ``TOOL_NAME``: no puede salirse de la carpeta.
        path = folder / f"{self._declared.name}-{stamp}-{secrets.token_hex(3)}.jpg"
        path.write_bytes(image)
        return path

    async def _description(self, image: bytes, question: str | None) -> str | None:
        """La captura ya está hecha y guardada: sin describer, o si falla, vale igual."""
        if self._describe is None:
            return None
        try:
            return await self._describe(image, question)
        except Exception as exc:  # noqa: BLE001 — degrada a propósito
            logger.warning("Falló la descripción de una captura (%s)", type(exc).__name__)
            return None

    def _invalid(self, detail: str) -> ToolResult:
        return self._failure(DeviceResponse.failure(ERROR_INVALID_ARGS, detail))

    def _failure(self, response: DeviceResponse) -> ToolResult:
        error = response.error or "device_error"
        body: dict[str, Any] = {"error": error}
        if response.detail:
            body["detalle"] = response.detail
        return ToolResult(
            tool_name=self.name,
            output=json.dumps(body, ensure_ascii=False),
            success=False,
            error=error,
            retryable=error in self._declared.retryable_errors - _NEVER_RETRYABLE,
        )


class DeviceToolSource(ITurnToolSource):
    """Las tools de dispositivo de los turnos de UN agente."""

    def __init__(
        self,
        *,
        get_central: Callable[[], DeviceHub | None],
        get_turn_devices: Callable[[], TurnDevices | None],
        get_turn_scope: Callable[[], TurnScope | None],
        agent: AgentRef,
        workspace: str,
        get_directory: Callable[[], UserDirectory | None] = lambda: None,
        describe: DescribeImage | None = None,
        reserved: Callable[[str], bool] = lambda _name: False,
    ) -> None:
        self._get_central = get_central
        self._reserved = reserved
        self._get_turn_devices = get_turn_devices
        self._get_turn_scope = get_turn_scope
        self._agent = agent
        self._workspace = workspace
        self._get_directory = get_directory
        self._describe = describe

    async def turn_tools(self) -> Sequence[ITool]:
        scope = self._get_turn_scope()
        central, turn_devices = self._get_central(), self._get_turn_devices()
        if central is None or turn_devices is None or scope is None or scope.identity is None:
            return ()
        user_id = scope.identity.chat_id
        if scope.identity.channel != USER_CHANNEL or not user_id:
            return ()
        in_use = await turn_devices.in_use(scope, user_id)

        def build(declared: ToolDeclaration, choices: Sequence[Choice], **options: Any) -> ITool:
            return DeviceTool(
                declared,
                choices=choices,
                origin=in_use.origin,
                user_id=user_id,
                agent=self._agent,
                central=central,
                get_directory=self._get_directory,
                workspace=self._workspace,
                describe=self._describe,
                **options,
            )

        offered = self._offered(central, user_id, in_use)
        taken = set(offered)
        tools: list[ITool] = []
        for name, offers in offered.items():
            declared = offers[0][1]
            if all(declared.same_for_the_agent(other) for _, other in offers):
                tools.append(build(declared, [choice for choice, _ in offers]))
                continue
            for choice, own in offers:
                unique = self._free_name(name, choice.label, taken)
                tools.append(build(own, [choice], only_on=choice.label, name=unique))
        for name in sorted(central.shared_by_others(user_id, self._agent.id) - offered.keys()):
            if (own_one := self._own_declaration(central, user_id, name)) is not None:
                tools.append(build(own_one, ()))
        return tools

    def _offered(
        self, central: DeviceHub, user_id: str, in_use: DevicesInUse
    ) -> dict[str, list[tuple[Choice, ToolDeclaration]]]:
        """Por tool, los dispositivos del turno que se la otorgan a este agente."""
        known = (central.announced(device_id) for device_id in in_use.device_ids)
        devices = [d for d in known if d is not None and d.user_id == user_id]
        labels = _labels(d.name for d in devices)
        offered: dict[str, list[tuple[Choice, ToolDeclaration]]] = {}
        for device, label in zip(devices, labels, strict=True):
            for name in device.toolset.tools:
                declared = central.granted(device.device_id, self._agent.id, name)
                if declared is not None:
                    offered.setdefault(name, []).append((Choice(device.device_id, label), declared))
        return offered

    def _free_name(self, tool: str, label: str, taken: set[str]) -> str:
        """``<tool>_<dispositivo>``, válido, sin repetir y sin pisar una tool del agente."""
        ascii_only = _normalize(label).encode("ascii", "ignore").decode()
        slug = "_".join("".join(c if c.isalnum() else " " for c in ascii_only).split())
        slug = slug[:MAX_SLUG_CHARS].strip("_") or "device"
        number = 1
        while True:
            suffix = f"_{slug}" if number == 1 else f"_{slug}_{number}"
            name = tool[: MAX_TOOL_NAME_CHARS - len(suffix)] + suffix
            if name not in taken and not self._reserved(name):
                taken.add(name)
                return name
            number += 1

    @staticmethod
    def _own_declaration(central: DeviceHub, user_id: str, name: str) -> ToolDeclaration | None:
        """La definición que dio de ``name`` un dispositivo del propio usuario."""
        for device in central.announced_by(user_id):
            declared = device.toolset.tools.get(name)
            if declared is not None and declared.shareable:
                return declared
        return None


def _labels(names: Iterable[str]) -> list[str]:
    """Los nombres de los dispositivos, distintos entre sí: dos iguales llevan ``(2)``."""
    labels: list[str] = []
    used: set[str] = set()
    for name in names:
        base = " ".join(name.split()) or "device"
        label, number = base, 2
        while _normalize(label) in used:
            label, number = f"{base} ({number})", number + 1
        used.add(_normalize(label))
        labels.append(label)
    return labels
