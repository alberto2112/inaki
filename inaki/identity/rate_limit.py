"""LimitadorDeCanjes — acota los canjes de token fallidos por puerta.

Vive en memoria y es UNO por proceso (lo comparten todos los bots): hay un bot por
agente y todos canjean contra el mismo ``identity.db``, así que un límite por bot
multiplicaría los intentos. La clave es la puerta ``(canal, id_externo)``.

Solo cuentan los FALLOS. Desde que se acumulan ``max_failed`` dentro de la
ventana, el siguiente intento ya no se valida: un intento bloqueado no se registra,
porque si renovara la ventana el bloqueo no vencería nunca.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

Clock = Callable[[], datetime]


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


class RedemptionLimiter:
    def __init__(
        self,
        max_failed: int = 5,
        window: timedelta = timedelta(hours=1),
        clock: Clock = _now_utc,
    ) -> None:
        self._maximum = max_failed
        self._window = window
        self._clock = clock
        self._failures: dict[tuple[str, str], deque[datetime]] = defaultdict(deque)

    def _purge(self, door: tuple[str, str]) -> deque[datetime]:
        failures = self._failures[door]
        limit = self._clock() - self._window
        while failures and failures[0] <= limit:
            failures.popleft()
        if not failures:
            self._failures.pop(door, None)
        return failures

    def is_blocked(self, channel: str, external_id: str) -> bool:
        """``True`` si la puerta ya acumuló el máximo de fallos en la ventana."""
        return len(self._purge((channel, external_id))) >= self._maximum

    def record_failure(self, channel: str, external_id: str) -> None:
        door = (channel, external_id)
        self._purge(door)
        self._failures[door].append(self._clock())

    def reserve(self, channel: str, external_id: str) -> datetime | None:
        """Reserva un intento ANTES de validar; ``None`` si la puerta está bloqueada.

        Comprobar y registrar es un solo paso sin ``await`` en medio: con updates
        concurrentes, una ráfaga desde una puerta no puede pasar el tope mientras los
        primeros intentos todavía se validan. El intento reservado cuenta como fallo
        hasta que ``release`` lo devuelva (canje correcto).
        """
        door = (channel, external_id)
        if len(self._purge(door)) >= self._maximum:
            return None
        mark = self._clock()
        self._failures[door].append(mark)
        return mark

    def release(self, channel: str, external_id: str, mark: datetime) -> None:
        """Devuelve un intento reservado que terminó bien: no cuenta como fallo."""
        failures = self._failures.get((channel, external_id))
        if failures is None:
            return
        try:
            failures.remove(mark)
        except ValueError:
            return  # ya salió de la ventana
        if not failures:
            self._failures.pop((channel, external_id), None)
