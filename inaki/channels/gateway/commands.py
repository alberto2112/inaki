"""Comandos slash del gateway (``/help``, ``/model``, ``/effort``, ``/temperature``,
``/scheduler``, ``/backup``, ``/reload``): el panel de Telegram, escrito en el texto del
mensaje.

Deterministas, sin LLM: el mensaje que empieza por un comando conocido no llega al agente;
su respuesta queda en la sesión como un mensaje del asistente. Un ``/algo`` que no es un
comando sigue siendo texto para el LLM.

Quién puede cada uno lo decide el rol del usuario autenticado:

- operador: todos; ``/model`` ``/effort`` ``/temperature`` leen sin argumentos y cambian
  con ellos (``config set``, efímero: se pierde con ``/reload``);
- invitado: solo lectura de ``/model`` ``/effort`` ``/temperature``, y un ``/help`` que
  lista solo esos tres.

El rol lo comprueba ESTE módulo: los comandos llaman a las tools sin pasar por el tool loop
del kernel, que es quien hace cumplir ``requires_operator`` en un turno.

``/backup`` es el atajo de la tool ``backup`` para la pantalla de exportar de la app: copia
los agentes elegidos (por defecto, el de la sesión) con las partes que nombra y la entrega
en la misma sesión.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.sessions import Session
from inaki.kernel.domain.identity import ResolvedUser, UserRole
from inaki.scheduler.domain.format import format_task_detail, format_task_list
from inaki.shared.channel_context import (
    ChannelContext,
    reset_current_channel_context,
    set_current_channel_context,
)
from inaki.shared.config_shortcuts import EFFORT, MODEL, TEMPERATURE, ConfigShortcut
from inaki.shared.errors import TaskNotFoundError

logger = logging.getLogger(__name__)

_SHORTCUTS: dict[str, ConfigShortcut] = {
    "model": MODEL,
    "effort": EFFORT,
    "temperature": TEMPERATURE,
}
_OPERATOR_ONLY = frozenset({"scheduler", "backup", "reload"})
COMMANDS = frozenset({"help", *_SHORTCUTS, *_OPERATOR_ONLY})
"""Los nombres que el gateway intercepta; cualquier otro ``/xxx`` va al LLM."""

# Markdown: la app pinta negritas, listas y `código`; una línea por comando, corta, se lee en el móvil.
_HELP_GUEST = (
    "**Modelo**\n"
    "- `/model` — Ver el modelo del LLM\n"
    "- `/effort` — Ver el reasoning effort\n"
    "- `/temperature` — Ver la temperatura\n"
    "\n"
    "**Ayuda**\n"
    "- `/help` — Este mensaje"
)
_HELP_OPERATOR = (
    "**Modelo** _(en caliente, sin persistir)_\n"
    "- `/model [[provider] modelo]` — Ver o cambiar el modelo; con provider, los dos\n"
    "- `/effort [nivel|off]` — Ver o cambiar el reasoning effort\n"
    "- `/temperature [valor]` — Ver o cambiar la temperatura\n"
    "\n"
    "**Tareas programadas**\n"
    "- `/scheduler list` — Listarlas\n"
    "- `/scheduler show <id>` — Detalle de una\n"
    "- `/scheduler enable <id>` — Habilitarla\n"
    "- `/scheduler disable <id>` — Deshabilitarla\n"
    "- `/scheduler run <id>` — Dispararla ahora (no toca su agenda)\n"
    "\n"
    "**Copias de seguridad**\n"
    "- `/backup export` — Copia de este agente, entregada aquí\n"
    "- `/backup send <id>` — Recibir aquí una copia ya hecha\n"
    "  Opciones de export: `agentes=todos|a,b` `subagentes` `extensiones` `datos` "
    "`config` `workspace`\n"
    "\n"
    "**Sistema**\n"
    "- `/reload` — Reiniciar el daemon (cierra y levanta todos los canales)\n"
    "- `/help` — Este mensaje"
)
_SCHEDULER_USAGE = (
    "Uso:\n"
    "/scheduler list\n"
    "/scheduler show <id>\n"
    "/scheduler enable <id>\n"
    "/scheduler disable <id>\n"
    "/scheduler run <id>"
)


_BACKUP_USAGE = (
    "Uso:\n"
    "/backup export [agentes=todos|a,b] [subagentes] [extensiones] [datos] [config] "
    "[workspace]\n"
    "/backup send <id>\n"
    "Sin agentes=, se copia el agente de esta sesión. Cada palabra incluye esa parte; la "
    "que falta, no viaja."
)
_BACKUP_PARTS = frozenset({"subagentes", "extensiones", "datos", "config", "workspace"})
_AGENTS_PREFIX = "agentes="
_ALL_AGENTS = "todos"


def backup_fields(agents: list[str] | None, parts: frozenset[str]) -> dict[str, object]:
    """La selección de ``/backup export``: ``agents`` (``None``: todos) y lo que nombran
    ``parts``.

    ``subagentes`` y ``extensiones`` son los que los agentes usan (``"needed"``, resuelto
    por el servicio); ``datos`` son sus bases con el recorte por defecto (sin el campo);
    ``workspace``, entero con todos los agentes y, si no, solo los ficheros que citan. Las
    cachés nunca: no caben en la app (el modelo solo pesa cientos de MB) y en una copia de
    algunos agentes solo sumarían lo que es de todos.
    """
    fields: dict[str, object] = {
        "sub_agents": "needed" if "subagentes" in parts else [],
        "extensions": "needed" if "extensiones" in parts else [],
        "config": "config" in parts,
        "workspace": ("all" if agents is None else "referenced")
        if "workspace" in parts
        else "none",
    }
    if agents is not None:
        fields = {"agents": agents, **fields}
    if "datos" not in parts:
        fields["databases"] = []
    return fields


class Reloader(Protocol):
    """El ``DaemonReloader``: el reload MANUAL descarta los overrides y dice cuáles."""

    def request_reload(self) -> list[str]: ...


@dataclass(frozen=True)
class Command:
    name: str
    args: list[str]


def parse(text: str | None) -> Command | None:
    """``/nombre arg...`` si ``nombre`` es un comando del gateway; si no, ``None``."""
    if text is None:
        return None
    words = text.strip().split()
    if not words or not words[0].startswith("/"):
        return None
    name = words[0][1:].lower()
    if name not in COMMANDS:
        return None
    return Command(name, words[1:])


class SlashCommands:
    """Ejecuta un ``Command`` para un usuario y una sesión; devuelve el texto de la respuesta."""

    def __init__(
        self, agents: Mapping[str, ReachableAgent], reloader: Reloader | None = None
    ) -> None:
        self._agents = agents
        self._reloader = reloader

    async def run(self, user: ResolvedUser, session: Session, command: Command) -> str:
        operator = user.role == UserRole.OPERATOR
        if command.name == "help":
            return _HELP_OPERATOR if operator else _HELP_GUEST
        if command.name in _OPERATOR_ONLY and not operator:
            return f"/{command.name} no está disponible para tu rol."
        agent = self._agents[session.agent_id]
        if command.name in _SHORTCUTS:
            return await self._config(
                user, session, agent, _SHORTCUTS[command.name], command.args, operator
            )
        if command.name == "scheduler":
            return await self._scheduler(agent, command.args)
        if command.name == "backup":
            return await self._backup(user, session, agent, command.args, operator)
        return self._reload(user)

    async def _config(
        self,
        user: ResolvedUser,
        session: Session,
        agent: ReachableAgent,
        shortcut: ConfigShortcut,
        args: list[str],
        operator: bool,
    ) -> str:
        """Atajo de la tool ``config``: sin argumentos ``get``, con ellos ``set``.

        Igual que en Telegram: la validación, la denylist, el no-op y el reload que aplica el
        cambio son los de ``config set``. El ``set`` corre con el ``ChannelContext`` de esta
        sesión publicado, para que la tool agende el aviso de "volví" tras el reinicio.
        """
        tools = agent.tools
        if tools is None:
            return "La tool config no está disponible en este proceso."
        if not args:
            outputs = [
                (
                    await tools.execute(
                        "config", {"operation": "get", "path": path}, operator=operator
                    )
                ).output
                for path in shortcut.reading
            ]
            return "\n".join(outputs)
        if not operator:
            return (
                f"Solo lectura: tu rol no puede cambiar la configuración. "
                f"Sin argumentos, {shortcut.command} muestra el valor actual."
            )
        if len(args) > shortcut.max_args:
            return f"Uso: {shortcut.command} {shortcut.usage}"
        try:
            path, value = shortcut.write(args)
        except ValueError:
            return f"Valor inválido para {shortcut.command}: '{' '.join(args)}'."
        token = set_current_channel_context(
            ChannelContext(channel_type=CHANNEL, user_id=user.user_id, chat_id=session.session_id)
        )
        try:
            result = await tools.execute(
                "config",
                {"operation": "set", "path": path, "value": value},
                operator=operator,
            )
        finally:
            reset_current_channel_context(token)
        logger.info(
            "%s vía gateway",
            shortcut.command,
            extra={"agent_id": session.agent_id, "user_id": user.user_id, "path": path},
        )
        return str(result.output)

    async def _scheduler(self, agent: ReachableAgent, args: list[str]) -> str:
        """``/scheduler {list|show|enable|disable|run} [id]``; ``run`` no toca la agenda."""
        uc = agent.schedule_task
        if uc is None:
            return "El scheduler no está inicializado en este proceso."
        if not args:
            return _SCHEDULER_USAGE
        sub = args[0].lower()
        if sub == "list":
            tasks = await uc.list_tasks()
            return format_task_list(tasks) if tasks else "No hay tareas programadas."
        if sub not in {"show", "enable", "disable", "run"}:
            return f"Sub-comando desconocido: {sub}. Usá list, show, enable, disable o run."
        if len(args) < 2:
            return f"Uso: /scheduler {sub} <id>"
        try:
            task_id = int(args[1])
        except ValueError:
            return f"ID inválido: {args[1]}"
        try:
            if sub == "show":
                return format_task_detail(await uc.get_task(task_id))
            if sub == "enable":
                await uc.enable_task(task_id)
                return f"Tarea {task_id} habilitada."
            if sub == "disable":
                await uc.disable_task(task_id)
                return f"Tarea {task_id} deshabilitada."
            return await self._run_task(agent, task_id)
        except TaskNotFoundError:
            return f"Tarea {task_id} no encontrada."
        except Exception as exc:
            logger.exception("Error en /scheduler %s %s", sub, task_id)
            return f"Error: {exc}"

    async def _backup(
        self,
        user: ResolvedUser,
        session: Session,
        agent: ReachableAgent,
        args: list[str],
        operator: bool,
    ) -> str:
        """``/backup export [partes]`` / ``/backup send <id>``: la tool ``backup`` con
        ``send``, con el ``ChannelContext`` de ESTA sesión, para que el ZIP llegue aquí."""
        tools = agent.tools
        if tools is None:
            return "La tool backup no está disponible en este proceso."
        sub = args[0].lower() if args else ""
        if sub == "export":
            lists = [w for w in args[1:] if w.lower().startswith(_AGENTS_PREFIX)]
            words = [w.lower() for w in args[1:] if w not in lists]
            unknown = [w for w in words if w not in _BACKUP_PARTS]
            if unknown:
                return f"Opción desconocida: {', '.join(unknown)}.\n{_BACKUP_USAGE}"
            agents: list[str] | None = [session.agent_id]
            if lists:
                names = lists[0][len(_AGENTS_PREFIX) :].split(",")
                if len(lists) > 1 or not all(names):
                    return f"Lista de agentes inválida: {' '.join(lists)}.\n{_BACKUP_USAGE}"
                # Los nombres no se pasan a minúsculas: son carpetas. Uno que no existe lo
                # rechaza el servicio, con su nombre.
                agents = None if names == [_ALL_AGENTS] else names
            kwargs: dict[str, object] = {
                "operation": "export",
                **backup_fields(agents, frozenset(words)),
                "send": True,
            }
        elif sub == "send" and len(args) == 2:
            kwargs = {"operation": "send", "job_id": args[1]}
        else:
            return _BACKUP_USAGE
        token = set_current_channel_context(
            ChannelContext(
                channel_type=CHANNEL,
                user_id=user.user_id,
                chat_id=session.session_id,
                reply_to=f"{user.user_id}/{session.session_id}",
            )
        )
        try:
            result = await tools.execute("backup", kwargs, operator=operator)
        finally:
            reset_current_channel_context(token)
        logger.info(
            "/backup %s vía gateway",
            sub,
            extra={"agent_id": session.agent_id, "user_id": user.user_id, "ok": result.success},
        )
        if not result.success:
            return result.error or "La copia falló."
        job = json.loads(result.output)
        if job.get("sent"):
            return f"Copia {job['id']} enviada ({job.get('size_human', '?')})."
        return (
            f"La copia {job['id']} sigue en curso. Cuando termine, mandá "
            f"/backup send {job['id']} para recibirla aquí."
        )

    @staticmethod
    async def _run_task(agent: ReachableAgent, task_id: int) -> str:
        runner = agent.manual_task_runner
        if runner is None:
            return "El disparo manual no está disponible en este proceso."
        result = await runner.run_task_now(task_id)
        if not result.success:
            return f"Tarea {task_id} falló: {result.error}"
        text = f"Tarea {task_id} ejecutada — agenda intacta."
        return f"{text}\n\n{result.output}" if result.output else text

    def _reload(self, user: ResolvedUser) -> str:
        """Pide el reload ANTES de responder: necesita la lista de overrides descartados."""
        if self._reloader is None:
            return "Reload no disponible en este proceso."
        discarded: list[Any] = self._reloader.request_reload() or []
        logger.info(
            "Reload solicitado vía /reload gateway",
            extra={"user_id": user.user_id, "overrides_descartados": len(discarded)},
        )
        text = "Reiniciando daemon..."
        if discarded:
            text += "\nSe descartan los cambios de runtime:\n" + "\n".join(
                f"- {line}" for line in discarded
            )
        return text
