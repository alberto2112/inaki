"""Comandos slash del TelegramBot (/start, /help, /scheduler, /ratelimit, ...).

Colaborador de ``TelegramBot`` con dependencias explícitas. Son el panel del
OPERADOR (con unos pocos comandos abiertos a todo usuario vinculado), deterministas, sin
LLM. Quién puede cada uno lo decide ``IIdentityGate.resolver`` con el ``user.id`` exacto
del remitente, nunca por turnos:

- vinculado (cualquier rol): ``/help``, ``/chatid`` (en cualquier chat) y ``/stop``
  ``/clear`` ``/new`` en su privado;
- operador: además ``/consolidate`` ``/reconcile`` ``/reload`` ``/scheduler`` ``/ratelimit``,
  la lectura de ``/model`` ``/effort`` ``/temperature`` y ``/stop`` ``/clear`` ``/new`` en un
  grupo; el ``set`` de esos tres, solo por privado;
- no vinculado o revocado: silencio.

Lo único que MUTAN en el proceso es la política de rate limit (``GroupRateLimit``), que el
flujo de grupos y el ingress de broadcast leen. ``/model``, ``/effort`` y ``/temperature``
no mutan nada propio: son atajos de la tool ``config`` del agente (``get`` sin argumentos,
``set`` con ellos)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from telegram import BotCommand, Message, Update
from telegram.ext import Application, ContextTypes

from inaki.channels.telegram.auth import TelegramAuth
from inaki.channels.telegram.compuerta import CANAL, CompuertaTelegram
from inaki.channels.telegram.message_mapper import _TIPOS_GRUPO, split_message
from inaki.channels.telegram.ports import TelegramBotPorts, TelegramBotSettings
from inaki.channels.telegram.rate_limit import GroupRateLimit
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.scheduler.domain.task import ScheduledTask
from inaki.shared.channel_context import (
    ChannelContext,
    reset_current_channel_context,
    set_current_channel_context,
)
from inaki.shared.errors import TaskNotFoundError

logger = logging.getLogger(__name__)

_EFFORT_APAGADO = frozenset({"off", "none", "null"})
"""Palabras con las que ``/effort`` desactiva el razonamiento (``reasoning_effort: null``)."""


def _set_model(args: list[str]) -> tuple[str, Any]:
    """``<modelo>`` cambia solo ``llm.model``; ``<provider> <modelo>`` cambia los dos.

    Los dos van en UN solo ``set`` sobre el bloque ``llm``: el id de un modelo solo
    tiene sentido dentro de su provider, y dos ``set`` seguidos validarían (y
    reiniciarían el daemon con) un par intermedio que nadie pidió.
    """
    if len(args) == 1:
        return "llm.model", args[0]
    provider, modelo = args
    return "llm", {"provider": provider, "model": modelo}


def _set_effort(args: list[str]) -> tuple[str, Any]:
    normalizado = args[0].strip().lower()
    return "llm.reasoning_effort", None if normalizado in _EFFORT_APAGADO else normalizado


def _set_temperature(args: list[str]) -> tuple[str, Any]:
    # Coma decimal aceptada: es lo que sale natural en un teclado en español.
    return "llm.temperature", float(args[0].replace(",", "."))


@dataclass(frozen=True)
class _AtajoDeConfig:
    """Un slash que es atajo de la tool ``config``.

    ``lectura`` son los paths que muestra sin argumentos; ``escritura`` traduce de 1 a
    ``max_args`` argumentos a ``(path, valor)`` del ``set`` (``ValueError`` si el valor
    no se puede interpretar).
    """

    comando: str
    uso: str
    lectura: tuple[str, ...]
    max_args: int
    escritura: Callable[[list[str]], tuple[str, Any]]


_MODEL = _AtajoDeConfig(
    "/model", "[provider] <modelo>", ("llm.provider", "llm.model"), 2, _set_model
)
_EFFORT = _AtajoDeConfig("/effort", "<nivel|off>", ("llm.reasoning_effort",), 1, _set_effort)
_TEMPERATURE = _AtajoDeConfig("/temperature", "<valor>", ("llm.temperature",), 1, _set_temperature)


class _Exige(Enum):
    """Qué le pide un slash a quien lo invoca."""

    VINCULADO = "vinculado"
    """Cualquier usuario vinculado."""
    OPERADOR = "operador"
    """Un usuario vinculado con rol operador."""
    SEGUN_CHAT = "segun_chat"
    """Vinculado en su privado; operador en un grupo (``/stop`` ``/clear`` ``/new``)."""


class SlashCommands:
    """Handlers de comandos + registro del menú de comandos en Telegram."""

    def __init__(
        self,
        *,
        ports: TelegramBotPorts,
        settings: TelegramBotSettings,
        app: Application,
        auth: TelegramAuth,
        compuerta: CompuertaTelegram,
        rate_limit: GroupRateLimit,
        reloader: Any,
    ) -> None:
        self._ports = ports
        self._settings = settings
        self._app = app
        self._auth = auth
        self._compuerta = compuerta
        self._rate_limit = rate_limit
        # DaemonReloader compartido — lo inyecta el composition root. Permite que
        # /reload cierre y reabra todos los canales del daemon. Opcional: en tests
        # o arranques sueltos puede ser None y /reload responde sin efecto.
        self._reloader = reloader

    async def _autorizar(
        self, update: Update, exige: _Exige, *, cualquier_chat: bool = False
    ) -> UsuarioResuelto | None:
        """El usuario vinculado que invoca el slash si cumple ``exige``; ``None`` = silencio.

        Resuelve por el ``user.id`` exacto del update (no vinculado, revocado o sin este
        agente entre los permitidos → ``None``).
        En un grupo, ``allowed_chat_ids`` manda (salvo ``cualquier_chat``, de ``/chatid``).
        """
        user = update.effective_user
        chat = update.effective_chat
        if user is None or chat is None:
            return None
        en_grupo = chat.type in _TIPOS_GRUPO
        if en_grupo and not cualquier_chat and not self._auth.is_allowed_chat(chat.id):
            return None
        usuario = await self._ports.identity_gate.resolver(CANAL, str(user.id))
        # Sin este agente entre los suyos, igual que la compuerta del turno: silencio.
        if usuario is None or not usuario.permite(self._settings.id):
            return None
        es_operador = usuario.rol == Rol.OPERADOR
        if exige is _Exige.OPERADOR or (exige is _Exige.SEGUN_CHAT and en_grupo):
            return usuario if es_operador else None
        return usuario

    async def cmd_chatid(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/chatid — responde con el ID del chat actual.

        Bypasea ``allowed_chat_ids`` para poder usarlo antes de agregar el grupo a la whitelist
        (bootstrap de configuración). Sigue exigiendo un usuario vinculado: si el remitente
        no lo está (o fue revocado), se ignora silenciosamente.

        Útil para obtener el ``chat_id`` de un grupo y agregarlo a ``allowed_chat_ids``.
        """
        user = update.effective_user
        chat = update.effective_chat
        message = update.message
        if user is None or chat is None or message is None:
            return
        if await self._autorizar(update, _Exige.VINCULADO, cualquier_chat=True) is None:
            return

        chat_id = chat.id
        chat_type = chat.type
        logger.info(
            "/chatid invocado",
            extra={
                "user_id": user.id,
                "chat_id": chat_id,
                "chat_type": chat_type,
            },
        )
        await message.reply_text(str(chat_id))

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/start — presentación del agente, y canje del token del enlace profundo.

        ``/start <token>`` (``t.me/<bot>?start=<token>``) es la MISMA compuerta que el texto
        plano (``canjear_desde``): no es un slash del operador. Sin argumentos: un vinculado
        recibe la presentación y un no vinculado, la respuesta de la compuerta ("No te
        conozco…"). En un grupo, silencio.
        """
        chat = update.effective_chat
        message = update.message
        if chat is None or message is None or update.effective_user is None:
            return
        if chat.type in _TIPOS_GRUPO:
            return
        if context.args:
            await self._compuerta.canjear_desde(update, context.args[0])
            return
        if await self._compuerta.admitir(update) is None:
            return
        await message.reply_text(f"Hola, soy {self._settings.name}. {self._settings.description}")

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        message = update.message
        if user is None or message is None:
            return
        if await self._autorizar(update, _Exige.VINCULADO) is None:
            return
        await message.reply_text(
            "/stop — Detener la tarea en curso de ESTE chat (kill-switch)\n"
            "/consolidate — Extraer recuerdos del historial\n"
            "/reconcile — Reconsiderar y consolidar recuerdos relacionados\n"
            "/clear — Limpiar historial de ESTE chat (privado o grupo)\n"
            "/new — Consolidar memoria y limpiar este chat (alias de /consolidate + /clear)\n"
            "/scheduler list — Listar tareas programadas\n"
            "/scheduler show <id> — Detalle de una tarea\n"
            "/scheduler enable <id> — Habilitar una tarea\n"
            "/scheduler disable <id> — Deshabilitar una tarea\n"
            "/scheduler run <id> — Disparar una tarea AHORA (no toca su agenda)\n"
            "/ratelimit — Mostrar/ajustar el rate limiter de grupos (autonomous) en runtime\n"
            "/model [[provider] modelo] — Ver o cambiar el modelo del LLM; con provider "
            "cambia los dos juntos (en caliente, sin persistir)\n"
            "/effort [nivel|off] — Ver o cambiar el reasoning effort (en caliente, sin persistir)\n"
            "/temperature [valor] — Ver o cambiar la temperatura (en caliente, sin persistir)\n"
            "/reload — Reiniciar el daemon (cierra y vuelve a levantar todos los canales)\n"
            "/start — Presentación\n"
            "/help — Este mensaje"
        )

    async def cmd_consolidate(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        message = update.message
        if user is None or message is None:
            return
        if await self._autorizar(update, _Exige.OPERADOR) is None:
            return
        uc = self._ports.consolidate_memory
        if uc is None:
            await message.reply_text("La consolidación de memoria no está disponible.")
            return
        await message.reply_text("Consolidando memoria...")
        try:
            result = await uc.execute()
            await message.reply_text(result)
        except Exception as exc:
            await message.reply_text(f"Error: {exc}")

    async def cmd_reconcile(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        message = update.message
        if user is None or message is None:
            return
        if await self._autorizar(update, _Exige.OPERADOR) is None:
            return
        uc = self._ports.reconcile_memory
        if uc is None:
            await message.reply_text("La reconciliación de memoria no está disponible.")
            return
        await message.reply_text("Reconciliando memoria...")
        try:
            result = await uc.execute()
            await message.reply_text(result)
        except Exception as exc:
            await message.reply_text(f"Error: {exc}")

    async def cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Kill-switch: aborta MECÁNICAMENTE el turno en curso de este chat.

        A diferencia de escribir "para" (que se inyecta al turno y depende de
        que el LLM lo obedezca), esto marca el flag de cancelación del scope:
        el tool loop lo chequea en cada checkpoint y antes de cada tool, corta,
        y responde con un resumen de dónde quedó el trabajo.
        """
        user = update.effective_user
        chat = update.effective_chat
        message = update.message
        if user is None or chat is None or message is None:
            return
        if await self._autorizar(update, _Exige.SEGUN_CHAT) is None:
            return
        scope = (self._settings.id, "telegram", str(chat.id))
        if await self._ports.scope_registry.request_cancel(scope):
            await message.reply_text("🛑 Parando la tarea en curso — te resumo en un momento.")
        else:
            await message.reply_text("No hay ninguna tarea corriendo en este chat.")

    async def cmd_clear(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Borra el historial SOLO del chat actual (privado o grupo).

        Un usuario vinculado lo usa en su privado; en un grupo, solo el operador."""
        user = update.effective_user
        chat = update.effective_chat
        message = update.message
        if user is None or chat is None or message is None:
            return
        if await self._autorizar(update, _Exige.SEGUN_CHAT) is None:
            return
        chat_id = str(chat.id)
        try:
            await self._ports.history.clear_history(
                channel="telegram",
                chat_id=chat_id,
            )
            await message.reply_text("Historial de este chat limpiado.")
        except Exception as exc:
            logger.exception(
                "Error en /clear Telegram para '%s' (chat_id=%s)",
                self._settings.id,
                chat_id,
            )
            await message.reply_text(f"Error: {exc}")

    async def cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Alias de ``/consolidate`` + ``/clear``: consolida la memoria y LUEGO limpia
        el historial de ESTE chat, para arrancar una conversación limpia sin perder
        lo aprendido.

        El orden es deliberado: consolidar EXTRAE los recuerdos del historial, así que
        hay que hacerlo ANTES de borrarlo. Si la consolidación falla, se ABORTA el clear
        (no se toca el historial) para no perder datos silenciosamente.
        """
        user = update.effective_user
        chat = update.effective_chat
        message = update.message
        if user is None or chat is None or message is None:
            return
        if await self._autorizar(update, _Exige.SEGUN_CHAT) is None:
            return
        chat_id = str(chat.id)

        # Fase 1 — consolidar: extrae recuerdos del historial antes de borrarlo.
        uc = self._ports.consolidate_memory
        if uc is not None:
            await message.reply_text("Consolidando memoria...")
            try:
                result = await uc.execute()
                await message.reply_text(result)
            except Exception as exc:
                logger.exception("Error consolidando en /new para '%s'", self._settings.id)
                await message.reply_text(
                    f"Error consolidando: {exc}\nNo limpio el historial para no perder datos."
                )
                return

        # Fase 2 — limpiar el historial del chat actual (solo si la fase 1 no falló).
        try:
            await self._ports.history.clear_history(
                channel="telegram",
                chat_id=chat_id,
            )
            await message.reply_text("Historial de este chat limpiado. Arrancamos de cero.")
        except Exception as exc:
            logger.exception(
                "Error limpiando en /new para '%s' (chat_id=%s)",
                self._settings.id,
                chat_id,
            )
            await message.reply_text(f"Error limpiando: {exc}")

    async def cmd_reload(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Reinicia el daemon: cierra todos los channels, recarga config y vuelve a levantar.

        Equivalente a ``inaki reload`` o ``POST /admin/reload``. El bot que recibió el
        comando se va a apagar como parte del reload.

        Es el reload MANUAL: descarta los overrides de runtime (``config set``) y el
        reply dice cuáles. Pide el reload ANTES de responder porque necesita la lista
        de descartados; la entrega la garantiza el drenaje del runner (``IChannel.stop``
        espera a los handlers en vuelo antes de cerrar el bot). Extiende un slash
        existente: el panel del operador, determinista y sin LLM.
        """
        user = update.effective_user
        chat = update.effective_chat
        message = update.message
        if user is None or chat is None or message is None:
            return
        if await self._autorizar(update, _Exige.OPERADOR) is None:
            return
        if self._reloader is None:
            await message.reply_text(
                "Reload no disponible — el bot no fue arrancado con DaemonReloader inyectado."
            )
            return
        descartados: list[str] = self._reloader.request_reload() or []
        logger.info(
            "Reload solicitado vía /reload Telegram",
            extra={
                "agent_id": self._settings.id,
                "user_id": user.id,
                "chat_id": chat.id,
                "overrides_descartados": len(descartados),
            },
        )
        texto = "Reiniciando daemon..."
        if descartados:
            texto += "\nSe descartan los cambios de runtime:\n" + "\n".join(
                f"- {linea}" for linea in descartados
            )
        await message.reply_text(texto)

    async def cmd_model(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """`/model [[provider] modelo]` — muestra o cambia ``llm.model`` (y ``llm.provider``)."""
        await self._config_slash(update, context, _MODEL)

    async def cmd_effort(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """`/effort [nivel|off]` — muestra o cambia ``llm.reasoning_effort`` (``off`` = null)."""
        await self._config_slash(update, context, _EFFORT)

    async def cmd_temperature(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """`/temperature [valor]` — muestra o cambia ``llm.temperature``."""
        await self._config_slash(update, context, _TEMPERATURE)

    async def _config_slash(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        atajo: _AtajoDeConfig,
    ) -> None:
        """Atajo de la tool ``config``: sin argumentos ``get``, con ellos ``set``.

        No reimplementa nada: la validación, la denylist, el no-op, el store en memoria
        y el reload que aplica el cambio son los de ``config set`` (efímero: se pierde
        con ``/reload`` o reinicio). Leer y cambiar es del operador vinculado; cambiar,
        además, solo por privado. El kernel hace cumplir ``requires_operator``
        en el tool loop, pero esto no es un turno: el canal decide ``es_operador`` y acá se
        aplica, igual que en un turno.

        El ``set`` corre con el ``ChannelContext`` de este chat publicado para que la
        tool agende el aviso de "volví con el cambio aplicado" tras el reinicio.
        """
        user = update.effective_user
        chat = update.effective_chat
        message = update.message
        if user is None or chat is None or message is None:
            return
        if await self._autorizar(update, _Exige.OPERADOR) is None:
            return
        tools = self._ports.tools
        if tools is None:
            await message.reply_text("La tool config no está disponible en este proceso.")
            return

        args = context.args or []
        if not args:
            salidas = [
                (await tools.execute("config", operation="get", path=path)).output
                for path in atajo.lectura
            ]
            await message.reply_text("\n".join(salidas))
            return

        if chat.type in _TIPOS_GRUPO:
            await message.reply_text(
                f"Cambiar la config es solo por privado. "
                f"Sin argumentos, {atajo.comando} muestra el valor actual."
            )
            return
        if len(args) > atajo.max_args:
            await message.reply_text(f"Uso: {atajo.comando} {atajo.uso}")
            return
        try:
            path, valor = atajo.escritura(args)
        except ValueError:
            await message.reply_text(f"Valor inválido para {atajo.comando}: '{' '.join(args)}'.")
            return

        contexto = ChannelContext(
            channel_type="telegram", user_id=str(user.id), chat_id=str(chat.id)
        )
        token = set_current_channel_context(contexto)
        try:
            resultado = await tools.execute("config", operation="set", path=path, value=valor)
        finally:
            reset_current_channel_context(token)
        logger.info(
            "%s vía Telegram",
            atajo.comando,
            extra={
                "agent_id": self._settings.id,
                "user_id": user.id,
                "path": path,
                "success": resultado.success,
            },
        )
        await message.reply_text(resultado.output)

    async def cmd_ratelimit(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """`/ratelimit [count [window] | reset]` — override en runtime del rate limiter.

        Sintaxis:
        - ``/ratelimit`` → muestra los valores actuales (count y ventana en segundos).
        - ``/ratelimit <count>`` → cambia solo el count. Clamp: 1..99.
        - ``/ratelimit <count> <window>`` → cambia ambos. Clamp: count 1..99, window 1..900s.
        - ``/ratelimit reset`` → vuelve a los valores de config.

        El cambio es solo en memoria — al reiniciar el daemon se reaplican los valores
        de ``~/.inaki/config/...``. Aplica al bot completo (todos los chats).
        """
        user = update.effective_user
        message = update.message
        if user is None or message is None:
            return
        if await self._autorizar(update, _Exige.OPERADOR) is None:
            return

        if not self._rate_limit.enabled:
            await message.reply_text(
                "El rate limiter solo aplica en grupos con behavior=autonomous — "
                "este agente no tiene ese modo configurado."
            )
            return

        args = context.args or []

        # Sin argumentos: mostrar estado actual.
        if not args:
            display_window = self._rate_limit.window_seconds
            await message.reply_text(
                f"Rate limiter actual (intervenciones consecutivas sin humano):\n"
                f"  count = {self._rate_limit.max_count} respuestas seguidas "
                f"(default: {self._rate_limit.default_max_count})\n"
                f"  window = {display_window}s de cooldown al llegar al count "
                f"(default: {self._rate_limit.default_window_seconds}s)\n"
                f"\nUn mensaje humano re-arma el contador al instante.\n"
                f"\n"
                f"Sintaxis:\n"
                f"  /ratelimit <count>\n"
                f"  /ratelimit <count> <window>\n"
                f"  /ratelimit reset"
            )
            return

        # Reset → volver a los valores de config.
        if args[0].lower() == "reset":
            self._rate_limit.restore_defaults()
            await message.reply_text(
                f"Rate limiter reseteado a config: "
                f"count={self._rate_limit.max_count}, "
                f"window={self._rate_limit.default_window_seconds}s."
            )
            return

        # Parseo de count.
        try:
            count_raw = int(args[0])
        except ValueError:
            await message.reply_text(
                f"Count inválido: '{args[0]}'. Debe ser un entero entre 1 y 99."
            )
            return

        if count_raw < 1:
            await message.reply_text("Count debe ser >= 1.")
            return

        # Clamp count a [1, 99].
        count = min(count_raw, 99)
        count_clamped = count_raw > 99

        # Parseo opcional de window.
        window: int | None = None
        window_clamped = False
        if len(args) >= 2:
            try:
                window_raw = int(args[1])
            except ValueError:
                await message.reply_text(
                    f"Window inválida: '{args[1]}'. Debe ser un entero entre 1 y 900 (segundos)."
                )
                return
            if window_raw < 1:
                await message.reply_text("Window debe ser >= 1 segundo.")
                return
            window = min(window_raw, 900)
            window_clamped = window_raw > 900

        self._rate_limit.set(count, window)

        # Construir respuesta con avisos de clamp si aplican.
        current_window = self._rate_limit.window_seconds
        partes = [f"Rate limiter actualizado: count={count}, window={current_window}s."]
        if count_clamped:
            partes.append(f"⚠ count clampeado de {count_raw} a 99 (máx).")
        if window_clamped:
            partes.append(f"⚠ window clampeada de {window_raw}s a 900s (máx).")
        partes.append("(en memoria — se pierde al reiniciar el daemon)")
        await message.reply_text("\n".join(partes))

    async def cmd_scheduler(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """`/scheduler {list|show|enable|disable|run} [id]` — gestión de tareas.

        ``run`` dispara la tarea AHORA sin tocar su agenda (mismo motor que
        ``inaki scheduler run <id>``: ``IManualTaskRunner.run_task_now``).
        """
        user = update.effective_user
        message = update.message
        if user is None or message is None:
            return
        if await self._autorizar(update, _Exige.OPERADOR) is None:
            return

        uc = self._ports.schedule_task
        if uc is None:
            await message.reply_text("El scheduler no está inicializado en este proceso.")
            return

        args = context.args or []
        if not args:
            await message.reply_text(
                "Uso:\n"
                "/scheduler list\n"
                "/scheduler show <id>\n"
                "/scheduler enable <id>\n"
                "/scheduler disable <id>\n"
                "/scheduler run <id>"
            )
            return

        sub = args[0].lower()

        if sub == "list":
            try:
                tasks = await uc.list_tasks()
            except Exception as exc:
                logger.exception("Error en /scheduler list para '%s'", self._settings.id)
                await message.reply_text(f"Error: {exc}")
                return
            if not tasks:
                await message.reply_text("No hay tareas programadas.")
                return
            await message.reply_text(self._format_task_list(tasks))
            return

        if sub in {"show", "enable", "disable", "run"}:
            if len(args) < 2:
                await message.reply_text(f"Uso: /scheduler {sub} <id>")
                return
            try:
                task_id = int(args[1])
            except ValueError:
                await message.reply_text(f"ID inválido: {args[1]}")
                return

            try:
                if sub == "show":
                    task = await uc.get_task(task_id)
                    await message.reply_text(self._format_task_detail(task))
                elif sub == "enable":
                    await uc.enable_task(task_id)
                    await message.reply_text(f"Tarea {task_id} habilitada.")
                elif sub == "disable":
                    await uc.disable_task(task_id)
                    await message.reply_text(f"Tarea {task_id} deshabilitada.")
                else:  # run
                    await self._scheduler_run(message, task_id)
            except TaskNotFoundError:
                await message.reply_text(f"Tarea {task_id} no encontrada.")
            except Exception as exc:
                logger.exception(
                    "Error en /scheduler %s %s para '%s'", sub, task_id, self._settings.id
                )
                await message.reply_text(f"Error: {exc}")
            return

        await message.reply_text(
            f"Sub-comando desconocido: {sub}. Usá list, show, enable, disable o run."
        )

    async def _scheduler_run(self, message: Message, task_id: int) -> None:
        """Dispara la tarea ``task_id`` on-demand y reporta el resultado.

        Espeja ``inaki scheduler run <id>``: NO destructivo (no toca status /
        next_run / executions_remaining) y queda en ``task_logs`` marcado como
        ``trigger=manual``. Las excepciones (incluida ``TaskNotFoundError``)
        suben al caller, que ya las mapea a mensajes de usuario.
        """
        runner = self._ports.manual_task_runner
        if runner is None:
            await message.reply_text("El disparo manual no está disponible en este proceso.")
            return

        await message.reply_text(f"Disparando tarea {task_id}...")
        result = await runner.run_task_now(task_id)

        if not result.success:
            await message.reply_text(f"Tarea {task_id} falló: {result.error}")
            return

        await message.reply_text(f"Tarea {task_id} ejecutada — agenda intacta.")
        # El output de un agent_send es la respuesta cruda del LLM: sin trocear,
        # Telegram rechaza con BadRequest cualquier texto de más de 4096 chars y
        # el usuario vería un "Error:" pese a que la tarea corrió bien.
        if result.output:
            for chunk in split_message(result.output):
                await message.reply_text(chunk)

    @staticmethod
    def _format_task_list(tasks: list[ScheduledTask]) -> str:
        lines = ["Tareas programadas:", ""]
        for t in tasks:
            flag = "✓" if t.enabled else "✗"
            next_run = t.next_run.isoformat() if t.next_run else "-"
            lines.append(
                f"{flag} [{t.id}] {t.name}\n"
                f"   kind={t.task_kind.value}, trigger={t.trigger_type.value}, next={next_run}"
            )
        return "\n".join(lines)

    @staticmethod
    def _format_task_detail(task: ScheduledTask) -> str:
        lines = [
            f"Tarea {task.id} — {task.name}",
            f"Descripción: {task.description or '-'}",
            f"Kind: {task.task_kind.value}",
            f"Trigger: {task.trigger_type.value}",
            f"Schedule: {task.schedule}",
            f"Enabled: {'sí' if task.enabled else 'no'}",
            f"Status: {task.status.value}",
            f"Next run: {task.next_run.isoformat() if task.next_run else '-'}",
            f"Last run: {task.last_run.isoformat() if task.last_run else '-'}",
        ]
        if task.executions_remaining is not None:
            lines.append(f"Executions remaining: {task.executions_remaining}")
        return "\n".join(lines)

    async def setup_commands(self) -> None:
        """Registra el menú de comandos en Telegram. Reemplaza cualquier lista previa
        (incluidos comandos viejos seteados desde BotFather)."""
        commands = [
            BotCommand("start", "Presentación del agente"),
            BotCommand("help", "Lista de comandos disponibles"),
            BotCommand("stop", "Detener la tarea en curso de este chat (kill-switch)"),
            BotCommand("clear", "Limpiar historial de este chat"),
            BotCommand("new", "Consolidar memoria y empezar de cero en este chat"),
            BotCommand("consolidate", "Extraer recuerdos del historial"),
            BotCommand("reconcile", "Reconsiderar recuerdos relacionados"),
            BotCommand("scheduler", "Gestionar tareas programadas (list/show/enable/disable/run)"),
            BotCommand("chatid", "Obtener el ID del chat actual (útil para configurar grupos)"),
            BotCommand(
                "ratelimit", "Ver/ajustar el rate limiter de grupos (autonomous) en runtime"
            ),
            BotCommand("model", "Ver o cambiar provider y modelo del LLM (en caliente)"),
            BotCommand("effort", "Ver o cambiar el reasoning effort (en caliente)"),
            BotCommand("temperature", "Ver o cambiar la temperatura del LLM (en caliente)"),
            BotCommand(
                "reload", "Reiniciar el daemon (cierra y vuelve a levantar todos los canales)"
            ),
        ]
        try:
            await self._app.bot.set_my_commands(commands)
            logger.info(
                "Telegram bot '%s': menú de comandos actualizado (%d comandos)",
                self._settings.id,
                len(commands),
            )
        except Exception as exc:
            logger.warning(
                "Telegram bot '%s': no se pudo actualizar el menú de comandos: %s",
                self._settings.id,
                exc,
            )
