"""``TelegramChannel`` — el ciclo de vida del canal, implementando ``IChannel``.

Arranca y detiene JUNTOS el bot (polling de PTB) y, si lo hay, el transporte de
broadcast del agente. El daemon ya no sabe qué es Telegram: itera ``IChannel``.

Orden de arranque (cada paso tiene un porqué):

1. Broadcast: el ``bind()`` ocurre en ``start()`` y PROPAGA si falla — acá se
   loguea como ``startup.resource`` con ``status=error`` y el bot arranca igual
   (``broadcast-arranque-observable``): un bot sin LAN es útil; un bot que no
   arranca por el LAN, no.
2. ``Application.initialize()`` + ``start()``: el lifecycle es manual a propósito,
   NO ``run_polling`` — el daemon coordina varios canales en un solo loop.
3. Comandos, validación del ``bot_username``, suscripción al trigger de broadcast.
4. Aviso "online" a los chats que escribieron mientras el daemon estaba caído,
   ANTES del polling (``initialize()`` no dispara ``post_init``; ver
   ``_announce_back_online``), y por eso el polling arranca con
   ``drop_pending_updates=False``: el backlog ya se confirmó a mano.

Si los pasos 2–4 fallan por RED, ``start()`` vuelve igual y una tarea de fondo los
reintenta hasta conectar (``telegram-arranque-sin-red``): tras un corte de luz la
máquina arranca antes de que el router tenga internet. Cualquier otro fallo (token
inválido) propaga: esperar no lo arregla.
"""

from __future__ import annotations

import asyncio
import logging

from telegram.error import BadRequest, NetworkError

from inaki.kernel.ports.channel_port import ChannelState, ChannelStatus, IChannel
from inaki.channels.telegram.bot import TelegramBot
from inaki.channels.telegram.broadcast.tcp import TcpBroadcastAdapter
from inaki.observability import startup_event

logger = logging.getLogger(__name__)

_RETRY_INITIAL_SECONDS = 5.0
_RETRY_MAX_SECONDS = 60.0
_STATUS_TIMEOUT_SECONDS = 5.0


async def _wait_before_retry(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _is_network_failure(exc: Exception) -> bool:
    """``BadRequest`` hereda de ``NetworkError`` pero es un request malformado, no la red."""
    return isinstance(exc, NetworkError) and not isinstance(exc, BadRequest)


def _without_network(kind: str | None) -> str:
    return "sin red con Telegram" + (f" ({kind})" if kind else "")


class TelegramChannel(IChannel):
    name = "telegram"

    def __init__(
        self,
        agent_id: str,
        bot: TelegramBot,
        broadcast: TcpBroadcastAdapter | None = None,
    ) -> None:
        self._agent_id = agent_id
        self._bot = bot
        self._broadcast = broadcast
        # Pasos ya dados del arranque: un reintento retoma, no repite (``Application.start``
        # levanta si ya corre, y suscribirse dos veces duplicaría cada broadcast).
        self._bot_started = False
        self._trigger_subscribed = False
        self._retry_task: asyncio.Task[None] | None = None
        # Tipo del último fallo al conectar (nunca su texto: puede llevar el token).
        self._failure: str | None = None

    @property
    def bot(self) -> TelegramBot:
        return self._bot

    async def start(self) -> None:
        if self._broadcast is not None:
            try:
                await self._broadcast.start()
                startup_event(
                    logger,
                    "broadcast",
                    status="ok",
                    agent=self._agent_id,
                    role=self._broadcast.role,
                    host=self._broadcast.host,
                    port=self._broadcast.port,
                )
            except Exception as exc:  # noqa: BLE001 — el bot arranca aunque el LAN no
                startup_event(
                    logger,
                    "broadcast",
                    status="error",
                    agent=self._agent_id,
                    reason=f"el puerto queda cerrado y ningún cliente podrá conectarse: {exc}",
                )

        try:
            await self._connect()
        except Exception as exc:
            if not _is_network_failure(exc):
                # El runner no detiene un canal que no arrancó: lo ya abierto (el puerto
                # del broadcast) se libera acá o el próximo reload lo encuentra ocupado.
                await self.stop()
                raise
            startup_event(
                logger,
                "telegram_bot",
                status="error",
                agent=self._agent_id,
                reason=f"sin red con Telegram: el bot queda mudo hasta que un reintento conecte: {exc}",
            )
            self._retry_task = asyncio.create_task(
                self._retry_until_connected(), name=f"telegram-connect:{self._agent_id}"
            )

    async def _connect(self) -> None:
        """Lleva el bot hasta el polling. Reentrante: retoma donde un intento previo falló."""
        try:
            await self._open_polling()
        except Exception as exc:
            self._failure = type(exc).__name__
            raise
        self._failure = None

    async def _open_polling(self) -> None:
        app = self._bot.application
        await app.initialize()
        if not self._bot_started:
            await app.start()
            self._bot_started = True
        await self._bot.setup_commands()
        await self._bot.verify_bot_username()
        if not self._trigger_subscribed:
            await self._bot.subscribe_broadcast_trigger()
            self._trigger_subscribed = True
        await self._bot.announce_back_online()
        updater = app.updater
        assert updater is not None, "PTB Application sin updater — config inesperada"
        await updater.start_polling(drop_pending_updates=False)
        startup_event(logger, "telegram_bot", status="ok", agent=self._agent_id, mode="polling")

    async def _retry_until_connected(self) -> None:
        """Reintenta sin tope mientras el fallo sea de red; otro fallo se loguea y corta."""
        delay = _RETRY_INITIAL_SECONDS
        while True:
            await _wait_before_retry(delay)
            try:
                await self._connect()
                return
            except Exception as exc:  # noqa: BLE001 — tarea de fondo: nadie más lo vería
                if not _is_network_failure(exc):
                    startup_event(
                        logger,
                        "telegram_bot",
                        status="error",
                        agent=self._agent_id,
                        reason=f"el bot queda mudo y no se reintenta: {exc}",
                    )
                    logger.exception("Telegram '%s': el bot no arrancó", self._agent_id)
                    return
                delay = min(delay * 2, _RETRY_MAX_SECONDS)
                logger.warning(
                    "Telegram '%s': sigue sin red, próximo intento en %.0f s: %s",
                    self._agent_id,
                    delay,
                    exc,
                )

    async def status(self) -> ChannelStatus:
        state, detail = await self._probe()
        return ChannelStatus(self.name, (self._agent_id,), state, detail)

    async def _probe(self) -> tuple[ChannelState, str | None]:
        if self._retry_task is not None and not self._retry_task.done():
            return ChannelState.RETRYING, _without_network(self._failure)
        if self._failure is not None:
            return ChannelState.ERROR, f"no arrancó ({self._failure})"
        if not self._bot_started:
            return ChannelState.STOPPED, None
        app = self._bot.application
        if app.updater is None or not app.updater.running:
            return ChannelState.ERROR, "dejó de pedir mensajes"
        # Haber arrancado no prueba que siga conectado: PTB reintenta el polling en silencio.
        try:
            await asyncio.wait_for(app.bot.get_me(), _STATUS_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 — el fallo ES la respuesta
            kind = type(exc).__name__
            if isinstance(exc, asyncio.TimeoutError) or _is_network_failure(exc):
                return ChannelState.RETRYING, _without_network(kind)
            return ChannelState.ERROR, f"Telegram rechaza al bot ({kind})"
        return ChannelState.OK, None

    async def stop(self) -> None:
        """Detiene el bot cumpliendo el contrato de drenaje de ``IChannel.stop``.

        ``updater.stop()`` deja de pedir updates y ``app.stop()`` espera las tasks de
        los handlers en vuelo (con ``concurrent_updates`` cada update ES una de ellas),
        así que la respuesta de un turno que pidió el reload llega antes del corte.
        """
        if self._retry_task is not None:
            self._retry_task.cancel()
            await asyncio.gather(self._retry_task, return_exceptions=True)
            self._retry_task = None
        if self._bot_started:
            app = self._bot.application
            updater = app.updater
            if updater is not None and updater.running:
                await updater.stop()
            if app.running:
                await app.stop()
            await app.shutdown()
            self._bot_started = False
        if self._broadcast is not None:
            try:
                await self._broadcast.stop()
            except Exception as exc:  # noqa: BLE001
                logger.error("Error deteniendo el broadcast de '%s': %s", self._agent_id, exc)
