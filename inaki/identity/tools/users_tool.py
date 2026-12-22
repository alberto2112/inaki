"""UsersTool — gestión de usuarios y tokens de registro desde la conversación.

Tercera superficie de ``ManageUsersUseCase`` (las otras: ``inaki users`` y el use case).
Tool privilegiada por operación: ``requires_operator=True`` con ``token_propio`` como
única operación desbloqueada (cualquier usuario vinculado pide el token de SU puerta
nueva). Despacho y autorización salen de ``operation_of(kwargs)``.

Entrega de tokens (``token_propio``, ``add`` y ``token <id>``): el token NUNCA viaja en un
``ToolResult`` ni en el historial. Lo entrega el canal por la propia conversación
(``IChannelSender.send_message(..., record_history=False, secret=True)``), así que el
modelo solo ve "token enviado" y el canal tampoco lo guarda. Antes de emitir se comprueba que la conversación tenga outbound vivo; si
el envío resolvió a otro destino (fallback a fichero) o falló, el token se invalida y se
loguea un ERROR sin el texto del token.

Invariante ``outbound-send-single-owner``: la tool no escribe en ``history.db``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

from inaki.identity.domain.token import TokenOrigin, GeneratedToken
from inaki.identity.use_cases.manage_users import ManageUsersUseCase
from inaki.kernel.domain.identity import UserRole
from inaki.kernel.ports.channel_port import IChannelSender
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.channel_context import TurnScope, current_turn_scope
from inaki.shared.errors import UserNotFoundError, UserAlreadyExistsError
from inaki.shared.identity import USER_CHANNEL

logger = logging.getLogger(__name__)

_OPERATIONS = [
    "add",
    "token",
    "token_propio",
    "list",
    "show",
    "links",
    "unlink",
    "role",
    "agents",
    "rename",
    "revoke",
]
_REFER_TO_CLI = "Usá `inaki users token <id>` desde la terminal."


class _Rejection(Exception):
    """Operación rechazada antes de tocar nada; el mensaje es apto para el modelo."""


def _is_true(value: Any) -> bool:
    """Booleano del LLM: ``True`` o el texto ``"true"``; ``"false"`` NO es verdadero."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True


class UsersTool(ITool):
    name = "users"
    description = (
        "Manage people who can talk to the agents and their registration tokens. "
        "Operations: 'token_propio' (any linked user, private chat only: sends YOU a "
        "one-time token to link another channel; takes no user parameter), and "
        "operator-only: 'add' (create user, needs 'usuario_id'; optional 'nombre', "
        "'operator', 'agentes'), 'token' (new token for 'usuario_id'), 'list', 'show', "
        "'links', 'unlink' ('canal' + 'id_externo'), 'role' ('rol'), 'agents' "
        "('agentes', empty = all), 'rename' ('nombre'), 'revoke'. Tokens are delivered "
        "by the chat itself and are never part of the tool result: never ask for or "
        "repeat a token."
    )
    routing_keywords = (
        "usuario token registro vincular canal invitar alta baja revocar operador "
        "generame un token vincular telegram nuevo usuario "
        "user token link register invite revoke operator new user "
        "utilisateur jeton lier inviter révoquer opérateur"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "operation": {"type": "string", "enum": _OPERATIONS},
            "usuario_id": {
                "type": "string",
                "description": "User slug (a-z, 0-9, '-'). Not used by 'token_propio'.",
            },
            "nombre": {"type": "string", "description": "Display name."},
            "operator": {"type": "boolean", "description": "'add': create as operator."},
            "agentes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Allowed agent ids; omitted or empty means all agents.",
            },
            "rol": {"type": "string", "enum": [r.value for r in UserRole]},
            "canal": {"type": "string", "description": "'unlink': channel name."},
            "id_externo": {"type": "string", "description": "'unlink': id in that channel."},
        },
        "required": ["operation"],
    }
    requires_operator = True
    operation_param = "operation"
    unlocked_operations = frozenset({"token_propio"})

    def __init__(
        self,
        *,
        manage: ManageUsersUseCase,
        sender: IChannelSender,
        agent_id: str,
        server_fingerprint: Callable[[], str | None] = lambda: None,
    ) -> None:
        """``server_fingerprint`` da la huella del certificado TLS del gateway (o ``None``
        si nunca se generó): va junto al token para que quien lo teclee en la app pueda
        compararla con la que la app le pide confirmar."""
        self._manage = manage
        self._sender = sender
        self._agent_id = agent_id
        self._server_fingerprint = server_fingerprint

    async def execute(self, **kwargs: Any) -> ToolResult:
        operation = self.operation_of(kwargs)
        try:
            if operation == "token_propio":
                return await self._own_token()
            if operation == "add":
                return await self._add(kwargs)
            if operation == "token":
                return await self._other_user_token(kwargs)
            if operation == "list":
                return self._ok([_user(u) for u in await self._manage.list()])
            if operation == "show":
                return self._ok(_user(await self._manage.show(self._id(kwargs))))
            if operation == "links":
                links = await self._manage.links(self._id(kwargs))
                return self._ok([_link(v) for v in links])
            if operation == "unlink":
                deletion = await self._manage.unlink(
                    self._required(kwargs, "canal"), self._required(kwargs, "id_externo")
                )
                return self._ok({"unlinked": deletion})
            if operation == "role":
                await self._manage.role(self._id(kwargs), UserRole(self._required(kwargs, "rol")))
                return self._ok({"updated": True})
            if operation == "agents":
                await self._manage.agents(self._id(kwargs), kwargs.get("agentes"))
                return self._ok({"updated": True})
            if operation == "rename":
                await self._manage.rename(self._id(kwargs), self._required(kwargs, "nombre"))
                return self._ok({"updated": True})
            if operation == "revoke":
                await self._manage.revoke(self._id(kwargs))
                return self._ok({"revoked": True})
            return self._fail(f"Operación desconocida: {operation!r}.", retryable=False)
        except _Rejection as exc:
            return self._fail(str(exc), retryable=False)
        except (UserNotFoundError, UserAlreadyExistsError, ValueError) as exc:
            return self._fail(str(exc), retryable=False)

    # -- operaciones que emiten un token ------------------------------------------------

    async def _own_token(self) -> ToolResult:
        scope = self._live_conversation()
        identity = scope.identity_key
        if identity.channel != USER_CHANNEL:
            raise _Rejection(
                "El token propio solo se pide en un chat privado con un usuario vinculado."
            )
        user_id = identity.chat_id
        token = await self._manage.token(user_id, source=TokenOrigin.SELF_SERVICE)
        await self._deliver(token, scope, for_target=user_id)
        return self._ok({"sent": True, "usuario_id": user_id})

    async def _add(self, kwargs: dict[str, Any]) -> ToolResult:
        scope = self._live_conversation()
        user, token = await self._manage.add(
            self._id(kwargs),
            name=kwargs.get("nombre") or None,
            operator=_is_true(kwargs.get("operator")),
            agents=kwargs.get("agentes"),
        )
        await self._deliver(token, scope, for_target=user.id)
        return self._ok({"sent": True, "usuario_id": user.id})

    async def _other_user_token(self, kwargs: dict[str, Any]) -> ToolResult:
        scope = self._live_conversation()
        user_id = self._id(kwargs)
        token = await self._manage.token(user_id)
        await self._deliver(token, scope, for_target=user_id)
        return self._ok({"sent": True, "usuario_id": user_id})

    def _live_conversation(self) -> TurnScope:
        """El scope del turno, solo si su conversación tiene outbound para entregar."""
        scope = current_turn_scope()
        if (
            scope is None
            or not scope.chat_id
            or not self._sender.is_conversational(scope.channel, self._agent_id)
        ):
            raise _Rejection(
                "No hay una conversación por la que entregar el token de forma segura. "
                + _REFER_TO_CLI
            )
        return scope

    async def _deliver(self, token: GeneratedToken, scope: TurnScope, *, for_target: str) -> None:
        """Manda el token por la conversación; si no se prueba la entrega, lo invalida."""
        target = f"{scope.channel}:{scope.chat_id}"
        text = (
            f"Token de registro para '{for_target}': {token.display()}\n"
            f"Canjealo en la puerta a vincular con /start {token.display()}"
        )
        fingerprint = self._fingerprint()
        if fingerprint is not None:
            text += (
                f"\nHuella del servidor: {fingerprint}\n"
                "Si lo tecleás en la app, la huella que te muestre tiene que coincidir."
            )
        try:
            result = await self._sender.send_message(
                target, text, agent_id=self._agent_id, record_history=False, secret=True
            )
        except Exception as exc:
            await self._invalidate(token)
            logger.error(
                "No se pudo entregar el token de '%s' por %s (%s); quedó invalidado.",
                for_target,
                target,
                type(exc).__name__,
            )
            raise _Rejection(
                "No se pudo entregar el token; quedó invalidado. " + _REFER_TO_CLI
            ) from None
        if result.resolved_target != result.original_target:
            await self._invalidate(token)
            logger.error(
                "El token de '%s' no llegó a la conversación %s (resolvió a %s); quedó invalidado.",
                for_target,
                target,
                result.resolved_target,
            )
            raise _Rejection(
                "No se pudo entregar el token por la conversación; quedó invalidado. "
                + _REFER_TO_CLI
            )

    def _fingerprint(self) -> str | None:
        """La huella, o ``None`` si no se puede leer: no tenerla no impide entregar el token."""
        try:
            return self._server_fingerprint()
        except Exception as exc:
            logger.warning(
                "No se pudo leer la huella del gateway (%s): el token sale sin ella.",
                type(exc).__name__,
            )
            return None

    async def _invalidate(self, token: GeneratedToken) -> None:
        try:
            await self._manage.invalidate(token)
        except Exception:
            logger.exception("No se pudo invalidar un token no entregado (expirará solo).")

    # -- helpers ------------------------------------------------------------------------

    @staticmethod
    def _required(kwargs: dict[str, Any], field: str) -> str:
        value = str(kwargs.get(field) or "").strip()
        if not value:
            raise _Rejection(f"'{field}' es requerido.")
        return value

    def _id(self, kwargs: dict[str, Any]) -> str:
        return self._required(kwargs, "usuario_id")

    def _ok(self, payload: Any) -> ToolResult:
        return ToolResult(
            tool_name=self.name, output=json.dumps(payload, ensure_ascii=False), success=True
        )

    def _fail(self, message: str, *, retryable: bool) -> ToolResult:
        return ToolResult(
            tool_name=self.name,
            output=json.dumps({"success": False, "error": message}, ensure_ascii=False),
            success=False,
            error=message,
            retryable=retryable,
        )


# Claves de salida de la tool: el LLM las ve (y el historial las guarda), así que son
# contrato y no siguen el nombre de los campos del dominio.
_USER_KEYS = {
    "id": "id",
    "name": "nombre",
    "role": "rol",
    "agents": "agentes",
    "created_at": "creado_en",
    "revoked_at": "revocado_en",
}
_LINK_KEYS = {
    "channel": "canal",
    "external_id": "id_externo",
    "user_id": "usuario_id",
    "label": "etiqueta",
    "created_at": "creado_en",
    "relabeled_at": "reetiquetado_en",
}


def _user(user: Any) -> dict[str, Any]:
    data = user.model_dump(mode="json")
    if user.agents is not None:
        data["agents"] = sorted(user.agents)
    return {_USER_KEYS[k]: v for k, v in data.items()}


def _link(link: Any) -> dict[str, Any]:
    return {_LINK_KEYS[k]: v for k, v in link.model_dump(mode="json").items()}
