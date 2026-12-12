"""UsersTool — gestión de usuarios y tokens de registro desde la conversación.

Tercera superficie de ``ManageUsersUseCase`` (las otras: ``inaki users`` y el use case).
Tool privilegiada por operación: ``requires_operator=True`` con ``token_propio`` como
única operación desbloqueada (cualquier usuario vinculado pide el token de SU puerta
nueva). Despacho y autorización salen de ``operation_of(kwargs)``.

Entrega de tokens (``token_propio``, ``add`` y ``token <id>``): el token NUNCA viaja en un
``ToolResult`` ni en el historial. Lo entrega el canal por la propia conversación
(``IChannelSender.send_message(..., record_history=False)``), así que el modelo solo ve
"token enviado". Antes de emitir se comprueba que la conversación tenga outbound vivo; si
el envío resolvió a otro destino (fallback a fichero) o falló, el token se invalida y se
loguea un ERROR sin el texto del token.

Invariante ``outbound-send-single-owner``: la tool no escribe en ``history.db``.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from inaki.identity.domain.token import OrigenToken, TokenGenerado
from inaki.identity.use_cases.manage_users import ManageUsersUseCase
from inaki.kernel.domain.identity import Rol
from inaki.kernel.ports.channel_port import IChannelSender
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.channel_context import TurnScope, current_turn_scope
from inaki.shared.errors import UsuarioNoEncontradoError, UsuarioYaExisteError
from inaki.shared.identity import CANAL_USUARIO

logger = logging.getLogger(__name__)

_OPERACIONES = [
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
_REMITE_A_CLI = "Usá `inaki users token <id>` desde la terminal."


class _Rechazo(Exception):
    """Operación rechazada antes de tocar nada; el mensaje es apto para el modelo."""


def _es_verdadero(valor: Any) -> bool:
    """Booleano del LLM: ``True`` o el texto ``"true"``; ``"false"`` NO es verdadero."""
    if isinstance(valor, str):
        return valor.strip().lower() == "true"
    return valor is True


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
            "operation": {"type": "string", "enum": _OPERACIONES},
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
            "rol": {"type": "string", "enum": [r.value for r in Rol]},
            "canal": {"type": "string", "description": "'unlink': channel name."},
            "id_externo": {"type": "string", "description": "'unlink': id in that channel."},
        },
        "required": ["operation"],
    }
    requires_operator = True
    operation_param = "operation"
    unlocked_operations = frozenset({"token_propio"})

    def __init__(
        self, *, manage: ManageUsersUseCase, sender: IChannelSender, agent_id: str
    ) -> None:
        self._manage = manage
        self._sender = sender
        self._agent_id = agent_id

    async def execute(self, **kwargs: Any) -> ToolResult:
        operacion = self.operation_of(kwargs)
        try:
            if operacion == "token_propio":
                return await self._token_propio()
            if operacion == "add":
                return await self._add(kwargs)
            if operacion == "token":
                return await self._token_de_otro(kwargs)
            if operacion == "list":
                return self._ok([_usuario(u) for u in await self._manage.list()])
            if operacion == "show":
                return self._ok(_usuario(await self._manage.show(self._id(kwargs))))
            if operacion == "links":
                vinculos = await self._manage.links(self._id(kwargs))
                return self._ok([v.model_dump(mode="json") for v in vinculos])
            if operacion == "unlink":
                borrado = await self._manage.unlink(
                    self._requerido(kwargs, "canal"), self._requerido(kwargs, "id_externo")
                )
                return self._ok({"unlinked": borrado})
            if operacion == "role":
                await self._manage.role(self._id(kwargs), Rol(self._requerido(kwargs, "rol")))
                return self._ok({"updated": True})
            if operacion == "agents":
                await self._manage.agents(self._id(kwargs), kwargs.get("agentes"))
                return self._ok({"updated": True})
            if operacion == "rename":
                await self._manage.rename(self._id(kwargs), self._requerido(kwargs, "nombre"))
                return self._ok({"updated": True})
            if operacion == "revoke":
                await self._manage.revoke(self._id(kwargs))
                return self._ok({"revoked": True})
            return self._fail(f"Operación desconocida: {operacion!r}.", retryable=False)
        except _Rechazo as exc:
            return self._fail(str(exc), retryable=False)
        except (UsuarioNoEncontradoError, UsuarioYaExisteError, ValueError) as exc:
            return self._fail(str(exc), retryable=False)

    # -- operaciones que emiten un token ------------------------------------------------

    async def _token_propio(self) -> ToolResult:
        scope = self._conversacion_viva()
        identidad = scope.clave_de_identidad
        if identidad.channel != CANAL_USUARIO:
            raise _Rechazo(
                "El token propio solo se pide en un chat privado con un usuario vinculado."
            )
        usuario_id = identidad.chat_id
        token = await self._manage.token(usuario_id, origen=OrigenToken.AUTOSERVICIO)
        await self._entregar(token, scope, para=usuario_id)
        return self._ok({"sent": True, "usuario_id": usuario_id})

    async def _add(self, kwargs: dict[str, Any]) -> ToolResult:
        scope = self._conversacion_viva()
        usuario, token = await self._manage.add(
            self._id(kwargs),
            nombre=kwargs.get("nombre") or None,
            operador=_es_verdadero(kwargs.get("operator")),
            agentes=kwargs.get("agentes"),
        )
        await self._entregar(token, scope, para=usuario.id)
        return self._ok({"sent": True, "usuario_id": usuario.id})

    async def _token_de_otro(self, kwargs: dict[str, Any]) -> ToolResult:
        scope = self._conversacion_viva()
        usuario_id = self._id(kwargs)
        token = await self._manage.token(usuario_id)
        await self._entregar(token, scope, para=usuario_id)
        return self._ok({"sent": True, "usuario_id": usuario_id})

    def _conversacion_viva(self) -> TurnScope:
        """El scope del turno, solo si su conversación tiene outbound para entregar."""
        scope = current_turn_scope()
        if (
            scope is None
            or not scope.chat_id
            or not self._sender.is_conversational(scope.channel, self._agent_id)
        ):
            raise _Rechazo(
                "No hay una conversación por la que entregar el token de forma segura. "
                + _REMITE_A_CLI
            )
        return scope

    async def _entregar(self, token: TokenGenerado, scope: TurnScope, *, para: str) -> None:
        """Manda el token por la conversación; si no se prueba la entrega, lo invalida."""
        destino = f"{scope.channel}:{scope.chat_id}"
        texto = (
            f"Token de registro para '{para}': {token.mostrar()}\n"
            f"Canjealo en la puerta a vincular con /start {token.mostrar()}"
        )
        try:
            resultado = await self._sender.send_message(
                destino, texto, agent_id=self._agent_id, record_history=False
            )
        except Exception as exc:
            await self._invalidar(token)
            logger.error(
                "No se pudo entregar el token de '%s' por %s (%s); quedó invalidado.",
                para,
                destino,
                type(exc).__name__,
            )
            raise _Rechazo(
                "No se pudo entregar el token; quedó invalidado. " + _REMITE_A_CLI
            ) from None
        if resultado.resolved_target != resultado.original_target:
            await self._invalidar(token)
            logger.error(
                "El token de '%s' no llegó a la conversación %s (resolvió a %s); quedó invalidado.",
                para,
                destino,
                resultado.resolved_target,
            )
            raise _Rechazo(
                "No se pudo entregar el token por la conversación; quedó invalidado. "
                + _REMITE_A_CLI
            )

    async def _invalidar(self, token: TokenGenerado) -> None:
        try:
            await self._manage.invalidar(token)
        except Exception:
            logger.exception("No se pudo invalidar un token no entregado (expirará solo).")

    # -- helpers ------------------------------------------------------------------------

    @staticmethod
    def _requerido(kwargs: dict[str, Any], campo: str) -> str:
        valor = str(kwargs.get(campo) or "").strip()
        if not valor:
            raise _Rechazo(f"'{campo}' es requerido.")
        return valor

    def _id(self, kwargs: dict[str, Any]) -> str:
        return self._requerido(kwargs, "usuario_id")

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


def _usuario(usuario: Any) -> dict[str, Any]:
    datos = usuario.model_dump(mode="json")
    if usuario.agentes is not None:
        datos["agentes"] = sorted(usuario.agentes)
    return datos
