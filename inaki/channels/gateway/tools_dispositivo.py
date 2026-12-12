"""Tools proxy de dispositivo: ``notify``, ``get_location``, ``send_sms`` y ``find_contact``.

Cada una manda la llamada al teléfono del usuario del turno a través de la
``CentralDeDispositivos`` del canal y devuelve lo que el teléfono contestó. El usuario sale
de la identidad del turno (``("user", <usuario_id>)``): un turno sin usuario vinculado (un
grupo, el scheduler) no tiene teléfono al que llamar y recibe ``device_unavailable``.

Con ``owner`` la llamada va al teléfono de OTRO usuario, resuelto por nombre (sin
mayúsculas ni tildes) o por id en el directorio de usuarios. Solo un operador puede
hacerlo (``not_operator``), y la central solo llega a un teléfono que comparte sus tools
(``not_shared``). Un ``owner`` que es el propio usuario es la llamada de siempre.

La central es del canal global (pasada 5 del ensamblado); las tools son por agente
(pasada 3), así que la resuelven por enlace tardío (``get_central``).
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Callable, Sequence
from typing import Any

from inaki.channels.gateway.dispositivos import (
    ERROR_NO_COMPARTIDO,
    ERROR_NO_DISPONIBLE,
    ERROR_TIMEOUT,
    CentralDeDispositivos,
    RespuestaDeDispositivo,
    Solicitante,
)
from inaki.channels.gateway.ports import DirectorioDeUsuarios, UsuarioDelDirectorio
from inaki.kernel.domain.identity import Rol
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.channel_context import TurnScope
from inaki.shared.identity import CANAL_USUARIO

MAX_DESTINATARIOS_SMS = 20

ERROR_NO_OPERADOR = "not_operator"
ERROR_OWNER_DESCONOCIDO = "unknown_owner"
ERROR_OWNER_AMBIGUO = "ambiguous_owner"

_OWNER_SCHEMA = {
    "type": "string",
    "description": (
        "Name (or user id) of ANOTHER user whose phone to use. Omit it for the phone of the "
        "user in this conversation. Only operators may use it, and only if that user shares "
        "their device tools."
    ),
}

_ERRORES_DE_OWNER = (
    "When 'owner' is used: not_operator (only operators can reach another user's phone; "
    "explain that, do not guess other causes), not_shared (that user does not share their "
    "device tools), unknown_owner, ambiguous_owner (several users match: ask which one and "
    "call again with the id listed)."
)

_NO_REINTENTABLES = frozenset(
    {
        ERROR_NO_DISPONIBLE,
        ERROR_NO_COMPARTIDO,
        ERROR_NO_OPERADOR,
        ERROR_OWNER_DESCONOCIDO,
        ERROR_OWNER_AMBIGUO,
        "tool_disabled",
        "permission_denied",
        "invalid_args",
        "rejected_by_user",
        "confirmation_timeout",
    }
)
"""Errores que no cambian por repetir la misma llamada enseguida."""


def _normalizar(nombre: str) -> str:
    """Sin mayúsculas, sin tildes y con los espacios colapsados: ``"  José  Pérez"`` →
    ``"jose perez"``."""
    descompuesto = unicodedata.normalize("NFKD", nombre)
    sin_tildes = "".join(c for c in descompuesto if not unicodedata.combining(c))
    return " ".join(sin_tildes.casefold().split())


def _coincidencias(
    usuarios: Sequence[UsuarioDelDirectorio], owner: str
) -> list[UsuarioDelDirectorio]:
    """Los usuarios activos cuyo id es ``owner`` o cuyo nombre coincide normalizado.

    Un id exacto gana: es la forma de desambiguar dos nombres iguales.
    """
    activos = [u for u in usuarios if u.revocado_en is None]
    por_id = [u for u in activos if u.id == owner.strip()]
    if por_id:
        return por_id
    buscado = _normalizar(owner)
    return [u for u in activos if _normalizar(u.nombre) == buscado]


class _ToolDeDispositivo(ITool):
    """Base: resuelve usuario y central, llama y traduce la respuesta a ``ToolResult``."""

    def __init__(
        self,
        *,
        get_central: Callable[[], CentralDeDispositivos | None],
        get_turn_scope: Callable[[], TurnScope | None],
        get_directorio: Callable[[], DirectorioDeUsuarios | None] | None = None,
    ) -> None:
        self._get_central = get_central
        self._get_turn_scope = get_turn_scope
        self._get_directorio = get_directorio or (lambda: None)
        self.parameters_schema = _con_owner(type(self).parameters_schema)

    def _args(self, kwargs: dict[str, Any]) -> dict[str, Any] | str:
        """Los args que viajan al teléfono, o el texto del error si no son válidos."""
        return {}

    def _reintentable(self, error: str) -> bool:
        return error not in _NO_REINTENTABLES

    def _usuario(self) -> str | None:
        scope = self._get_turn_scope()
        if scope is None or scope.identidad is None:
            return None
        if scope.identidad.channel != CANAL_USUARIO:
            return None
        return scope.identidad.chat_id or None

    async def _resolver_owner(
        self, usuario: str, owner: str
    ) -> tuple[str, Solicitante | None] | RespuestaDeDispositivo:
        """``(dueño, solicitante)`` de la llamada, o el error que corta antes de llamar.

        El solicitante es ``None`` cuando el dueño es el propio usuario del turno.
        """
        directorio = self._get_directorio()
        usuarios = list(await directorio.listar_usuarios()) if directorio else []
        candidatos = _coincidencias(usuarios, owner)
        if len(candidatos) == 1 and candidatos[0].id == usuario:
            return usuario, None
        # El rol se mira ANTES de contar nada sobre los demás: a quien no es operador ni
        # ``unknown_owner`` ni ``ambiguous_owner`` le revelan qué usuarios existen.
        quien = next((u for u in usuarios if u.id == usuario and u.revocado_en is None), None)
        if quien is None or quien.rol != Rol.OPERADOR:
            return RespuestaDeDispositivo.fallo(
                ERROR_NO_OPERADOR,
                "Only operators can use another user's phone; the user in this conversation "
                "is not an operator. The other user's phone settings have nothing to do "
                "with it.",
            )
        if not candidatos:
            return RespuestaDeDispositivo.fallo(
                ERROR_OWNER_DESCONOCIDO, f"No active user is called {owner.strip()!r}."
            )
        if len(candidatos) > 1:
            lista = ", ".join(f"{c.nombre} (id: {c.id})" for c in candidatos)
            return RespuestaDeDispositivo.fallo(
                ERROR_OWNER_AMBIGUO,
                f"Several users match {owner.strip()!r}: {lista}. Ask which one and pass "
                "its id as 'owner'.",
            )
        return candidatos[0].id, Solicitante(id=quien.id, nombre=quien.nombre)

    async def execute(self, **kwargs: Any) -> ToolResult:
        owner = kwargs.pop("owner", None)
        args = self._args(kwargs)
        if isinstance(args, str):
            return self._fallo(RespuestaDeDispositivo.fallo("invalid_args", args))
        usuario = self._usuario()
        if usuario is None:
            return self._fallo(
                RespuestaDeDispositivo.fallo(
                    ERROR_NO_DISPONIBLE,
                    "This conversation is not linked to a user, so there is no device to call.",
                )
            )
        central = self._get_central()
        if central is None:
            return self._fallo(
                RespuestaDeDispositivo.fallo(
                    ERROR_NO_DISPONIBLE, "The gateway channel is not running."
                )
            )
        if isinstance(owner, str) and owner.strip():
            resuelto = await self._resolver_owner(usuario, owner)
            if isinstance(resuelto, RespuestaDeDispositivo):
                return self._fallo(resuelto)
            dueno, solicitante = resuelto
        else:
            dueno, solicitante = usuario, None
        if solicitante is None:
            respuesta = await central.llamar(dueno, self.name, args)
        else:
            respuesta = await central.llamar(dueno, self.name, args, solicitante=solicitante)
        if not respuesta.ok:
            return self._fallo(respuesta)
        return ToolResult(
            tool_name=self.name,
            output=json.dumps(respuesta.resultado, ensure_ascii=False),
            success=True,
        )

    def _fallo(self, respuesta: RespuestaDeDispositivo) -> ToolResult:
        error = respuesta.error or "device_error"
        cuerpo: dict[str, Any] = {"error": error}
        if respuesta.detalle:
            cuerpo["detalle"] = respuesta.detalle
        return ToolResult(
            tool_name=self.name,
            output=json.dumps(cuerpo, ensure_ascii=False),
            success=False,
            error=error,
            retryable=self._reintentable(error),
        )


def _con_owner(schema: dict[str, Any]) -> dict[str, Any]:
    """El schema de la tool con ``owner`` opcional agregado a sus propiedades."""
    return {**schema, "properties": {**schema.get("properties", {}), "owner": _OWNER_SCHEMA}}


def _texto(kwargs: dict[str, Any], campo: str) -> str | None:
    valor = kwargs.get(campo)
    if not isinstance(valor, str) or not valor.strip():
        return None
    return valor


class NotifyTool(_ToolDeDispositivo):
    name = "notify"
    description = (
        "Show a notification on the user's phone (the Inaki Android app). Use it when the user "
        'asks to be notified or reminded on their phone. Returns {"shown": true} on success. '
        "Errors: device_unavailable (no phone connected with this tool enabled), "
        "device_timeout, tool_disabled, permission_denied."
        " " + _ERRORES_DE_OWNER
    )
    routing_keywords = (
        "notificación en el móvil, avísame en el teléfono, notifícame, push; "
        "phone notification, notify me on my phone, alert on mobile; "
        "notification sur le téléphone, notifie-moi sur mon portable"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Notification title."},
            "text": {"type": "string", "description": "Notification body."},
        },
        "required": ["title", "text"],
    }

    def _args(self, kwargs: dict[str, Any]) -> dict[str, Any] | str:
        title, text = _texto(kwargs, "title"), _texto(kwargs, "text")
        if title is None or text is None:
            return "'title' and 'text' must be non-empty strings."
        return {"title": title, "text": text}


class GetLocationTool(_ToolDeDispositivo):
    name = "get_location"
    description = (
        "Get the current location of the user's phone (the Inaki Android app). Returns "
        '{"lat", "lon", "accuracy_m", "time"} with time in ISO-8601 UTC. Errors: '
        "device_unavailable (no phone connected with this tool enabled), device_timeout, "
        "tool_disabled, permission_denied, location_unavailable."
        " " + _ERRORES_DE_OWNER
    )
    routing_keywords = (
        "dónde estoy, mi ubicación, localización del móvil, GPS; "
        "where am I, my location, phone location, current position; "
        "où suis-je, ma position, localisation du téléphone"
    )
    parameters_schema = {"type": "object", "properties": {}}

    def _reintentable(self, error: str) -> bool:
        return error in (ERROR_TIMEOUT, "location_unavailable")


class SendSmsTool(_ToolDeDispositivo):
    name = "send_sms"
    description = (
        "Send the same SMS from the user's phone (the Inaki Android app) to one or more "
        f"recipients (1 to {MAX_DESTINATARIOS_SMS} phone numbers). The phone applies its own "
        "policy: it may ask the user to confirm, and may refuse numbers that are not in the "
        'contacts. Returns {"results": [{"to", "status"}]} with status sent, failed or '
        "not_in_contacts per recipient. Errors: device_unavailable, device_timeout, "
        "tool_disabled, permission_denied, invalid_args, rejected_by_user (the user said no), "
        "confirmation_timeout (the user did not answer the confirmation in time; nothing was "
        "sent and it is not a refusal: ask the user before trying again). Never resend after "
        "device_timeout without asking the user: the SMS may have gone out. When the user "
        "names a person instead of a number, call find_contact first."
        " " + _ERRORES_DE_OWNER
    )
    routing_keywords = (
        "enviar SMS, mandar un mensaje de texto, escribir un SMS a; "
        "send SMS, text message, send a text to; "
        "envoyer un SMS, envoyer un texto à"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "to": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": MAX_DESTINATARIOS_SMS,
                "description": "Recipient phone numbers (international format preferred).",
            },
            "text": {"type": "string", "description": "SMS text, the same for every recipient."},
        },
        "required": ["to", "text"],
    }

    def _args(self, kwargs: dict[str, Any]) -> dict[str, Any] | str:
        to = kwargs.get("to")
        if isinstance(to, str):
            to = [to]
        if (
            not isinstance(to, list)
            or not 1 <= len(to) <= MAX_DESTINATARIOS_SMS
            or not all(isinstance(n, str) and n.strip() for n in to)
        ):
            return f"'to' must be a list of 1 to {MAX_DESTINATARIOS_SMS} phone numbers."
        text = _texto(kwargs, "text")
        if text is None:
            return "'text' must be a non-empty string."
        return {"to": [n.strip() for n in to], "text": text}

    def _reintentable(self, error: str) -> bool:
        # Ni el timeout: el SMS pudo salir y un reintento lo duplicaría.
        return False


class FindContactTool(_ToolDeDispositivo):
    name = "find_contact"
    description = (
        "Look up contacts by name in the address book of the user's phone (the Inaki Android "
        'app). Returns {"contacts": [{"name", "numbers"}]} with at most 10 contacts that have '
        "a phone number; an empty list when nothing matches. Use it to get the number before "
        "send_sms when the user gives a name. If several contacts or numbers match, ask the "
        "user which one before sending anything. Errors: device_unavailable, device_timeout, "
        "tool_disabled, permission_denied, invalid_args."
        " " + _ERRORES_DE_OWNER
    )
    routing_keywords = (
        "buscar contacto, número de teléfono de, agenda, contactos del móvil; "
        "find contact, phone number of, address book, look up a contact; "
        "chercher un contact, numéro de téléphone de, carnet d'adresses"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Name or part of the name to look for (e.g. a first name).",
            },
        },
        "required": ["query"],
    }

    def _args(self, kwargs: dict[str, Any]) -> dict[str, Any] | str:
        query = _texto(kwargs, "query")
        if query is None:
            return "'query' must be a non-empty string."
        return {"query": query.strip()}

    def _reintentable(self, error: str) -> bool:
        return error == ERROR_TIMEOUT


def construir_tools_de_dispositivo(
    *,
    get_central: Callable[[], CentralDeDispositivos | None],
    get_turn_scope: Callable[[], TurnScope | None],
    get_directorio: Callable[[], DirectorioDeUsuarios | None] | None = None,
) -> list[ITool]:
    return [
        cls(get_central=get_central, get_turn_scope=get_turn_scope, get_directorio=get_directorio)
        for cls in (NotifyTool, GetLocationTool, SendSmsTool, FindContactTool)
    ]
