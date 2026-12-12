"""Rate limit en memoria por IP de cliente (ventana deslizante)."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable


class IpLimiter:
    """Permite hasta ``maximo`` eventos por ``ventana`` segundos y por clave (IP).

    En memoria y por proceso: alcanza para un único listener. Las claves sin
    eventos vigentes se descartan una vez por ventana, y además nunca hay más de
    ``max_keys``: una clave nueva por encima del tope desaloja a la menos usada.
    Desalojar es seguro porque esa clave solo vuelve con el cupo que ya tendría
    cualquier IP nueva, y los fallos de canje tienen además un tope global.
    """

    def __init__(
        self,
        maximum: int,
        *,
        window: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ) -> None:
        if max_keys < 1:
            raise ValueError(f"max_claves tiene que ser al menos 1 (vino {max_keys}).")
        self._maximum = maximum
        self._max_keys = max_keys
        self._window = window
        self._clock = clock
        self._events: dict[str, deque[float]] = {}
        self._last_cleanup = clock()

    def allow(self, key: str) -> bool:
        """Registra un evento de ``clave``; ``False`` si supera el límite (y no lo cuenta)."""
        now_ts = self._clock()
        self._cleanup(now_ts)
        tail = self._queue(key)
        while tail and now_ts - tail[0] >= self._window:
            tail.popleft()
        if len(tail) >= self._maximum:
            return False
        tail.append(now_ts)
        return True

    def reserve(self, key: str) -> float | None:
        """Cuenta un evento por adelantado; ``None`` si ya no hay cupo.

        Para contar FALLOS que se conocen tarde (después de un ``await``): se reserva
        antes, y si el resultado no fue un fallo se ``libera``. Así una ráfaga
        concurrente no supera el tope mientras espera la respuesta.
        """
        now_ts = self._clock()
        self._cleanup(now_ts)
        tail = self._queue(key)
        while tail and now_ts - tail[0] >= self._window:
            tail.popleft()
        if len(tail) >= self._maximum:
            return None
        tail.append(now_ts)  # la misma marca que devolvemos: ``release`` la encuentra
        return now_ts

    def release(self, key: str, mark: float) -> None:
        """Devuelve el cupo reservado con ``marca`` (el evento no fue un fallo)."""
        tail = self._events.get(key)
        if tail is not None and mark in tail:
            tail.remove(mark)

    def seconds_to_retry(self, key: str) -> int:
        tail = self._events.get(key)
        if not tail:
            return 1
        return max(1, int(self._window - (self._clock() - tail[0])) + 1)

    def _queue(self, key: str) -> deque[float]:
        """La cola de ``clave``, marcada como la más recién usada.

        El dict conserva el orden de inserción: re-insertar al usar deja al frente la
        clave menos usada, que es la que sale si una clave nueva supera el tope.
        """
        tail = self._events.pop(key, None)
        if tail is None:
            tail = deque()
            while len(self._events) >= self._max_keys:
                del self._events[next(iter(self._events))]
        self._events[key] = tail
        return tail

    def _cleanup(self, now_ts: float) -> None:
        if now_ts - self._last_cleanup < self._window:
            return
        self._last_cleanup = now_ts
        expired = [k for k, c in self._events.items() if not c or now_ts - c[-1] >= self._window]
        for k in expired:
            del self._events[k]
