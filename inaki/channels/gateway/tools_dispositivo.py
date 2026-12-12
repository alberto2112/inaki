"""Tools proxy de dispositivo: ``notify``, ``get_location``, ``send_sms`` y ``find_contact``.

Cada una manda la llamada al teléfono del usuario del turno a través de la
``CentralDeDispositivos`` del canal y devuelve lo que el teléfono contestó. El usuario sale
de la identidad del turno (``("user", <usuario_id>)``): un turno sin usuario vinculado (un
grupo, el scheduler) no tiene teléfono al que llamar y recibe ``device_unavailable``.

La central es del canal global (pasada 5 del ensamblado); las tools son por agente
(pasada 3), así que la resuelven por enlace tardío (``get_central``).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from inaki.channels.gateway.dispositivos import (
    ERROR_NO_DISPONIBLE,
    ERROR_TIMEOUT,
    CentralDeDispositivos,
    RespuestaDeDispositivo,
)
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.channel_context import TurnScope
from inaki.shared.identity import CANAL_USUARIO

MAX_DESTINATARIOS_SMS = 20

_NO_REINTENTABLES = frozenset(
    {
        ERROR_NO_DISPONIBLE,
        "tool_disabled",
        "permission_denied",
        "invalid_args",
        "rejected_by_user",
        "confirmation_timeout",
    }
)
"""Errores que no cambian por repetir la misma llamada enseguida."""


class _ToolDeDispositivo(ITool):
    """Base: resuelve usuario y central, llama y traduce la respuesta a ``ToolResult``."""

    def __init__(
        self,
        *,
        get_central: Callable[[], CentralDeDispositivos | None],
        get_turn_scope: Callable[[], TurnScope | None],
    ) -> None:
        self._get_central = get_central
        self._get_turn_scope = get_turn_scope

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

    async def execute(self, **kwargs: Any) -> ToolResult:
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
        respuesta = await central.llamar(usuario, self.name, args)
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
) -> list[ITool]:
    return [
        cls(get_central=get_central, get_turn_scope=get_turn_scope)
        for cls in (NotifyTool, GetLocationTool, SendSmsTool, FindContactTool)
    ]
