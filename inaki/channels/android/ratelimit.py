"""Rate limit en memoria por IP de cliente (ventana deslizante)."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable


class LimitadorPorIp:
    """Permite hasta ``maximo`` eventos por ``ventana`` segundos y por clave (IP).

    En memoria y por proceso: alcanza para un único listener. Las claves sin
    eventos vigentes se descartan una vez por ventana, y además nunca hay más de
    ``max_claves``: una clave nueva por encima del tope desaloja a la menos usada.
    Desalojar es seguro porque esa clave solo vuelve con el cupo que ya tendría
    cualquier IP nueva, y los fallos de canje tienen además un tope global.
    """

    def __init__(
        self,
        maximo: int,
        *,
        ventana: float = 60.0,
        reloj: Callable[[], float] = time.monotonic,
        max_claves: int = 10_000,
    ) -> None:
        if max_claves < 1:
            raise ValueError(f"max_claves tiene que ser al menos 1 (vino {max_claves}).")
        self._maximo = maximo
        self._max_claves = max_claves
        self._ventana = ventana
        self._reloj = reloj
        self._eventos: dict[str, deque[float]] = {}
        self._ultima_limpieza = reloj()

    def permitir(self, clave: str) -> bool:
        """Registra un evento de ``clave``; ``False`` si supera el límite (y no lo cuenta)."""
        ahora = self._reloj()
        self._limpiar(ahora)
        cola = self._cola(clave)
        while cola and ahora - cola[0] >= self._ventana:
            cola.popleft()
        if len(cola) >= self._maximo:
            return False
        cola.append(ahora)
        return True

    def reservar(self, clave: str) -> float | None:
        """Cuenta un evento por adelantado; ``None`` si ya no hay cupo.

        Para contar FALLOS que se conocen tarde (después de un ``await``): se reserva
        antes, y si el resultado no fue un fallo se ``libera``. Así una ráfaga
        concurrente no supera el tope mientras espera la respuesta.
        """
        ahora = self._reloj()
        self._limpiar(ahora)
        cola = self._cola(clave)
        while cola and ahora - cola[0] >= self._ventana:
            cola.popleft()
        if len(cola) >= self._maximo:
            return None
        cola.append(ahora)  # la misma marca que devolvemos: ``liberar`` la encuentra
        return ahora

    def liberar(self, clave: str, marca: float) -> None:
        """Devuelve el cupo reservado con ``marca`` (el evento no fue un fallo)."""
        cola = self._eventos.get(clave)
        if cola is not None and marca in cola:
            cola.remove(marca)

    def segundos_para_reintentar(self, clave: str) -> int:
        cola = self._eventos.get(clave)
        if not cola:
            return 1
        return max(1, int(self._ventana - (self._reloj() - cola[0])) + 1)

    def _cola(self, clave: str) -> deque[float]:
        """La cola de ``clave``, marcada como la más recién usada.

        El dict conserva el orden de inserción: re-insertar al usar deja al frente la
        clave menos usada, que es la que sale si una clave nueva supera el tope.
        """
        cola = self._eventos.pop(clave, None)
        if cola is None:
            cola = deque()
            while len(self._eventos) >= self._max_claves:
                del self._eventos[next(iter(self._eventos))]
        self._eventos[clave] = cola
        return cola

    def _limpiar(self, ahora: float) -> None:
        if ahora - self._ultima_limpieza < self._ventana:
            return
        self._ultima_limpieza = ahora
        vencidas = [k for k, c in self._eventos.items() if not c or ahora - c[-1] >= self._ventana]
        for k in vencidas:
            del self._eventos[k]
