"""LimitadorDeCanjes — acota los canjes de token fallidos por puerta.

Vive en memoria y es UNO por proceso (lo comparten todos los bots): hay un bot por
agente y todos canjean contra el mismo ``identity.db``, así que un límite por bot
multiplicaría los intentos. La clave es la puerta ``(canal, id_externo)``.

Solo cuentan los FALLOS. Desde que se acumulan ``maximo_fallidos`` dentro de la
ventana, el siguiente intento ya no se valida: un intento bloqueado no se registra,
porque si renovara la ventana el bloqueo no vencería nunca.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

Reloj = Callable[[], datetime]


def _ahora_utc() -> datetime:
    return datetime.now(timezone.utc)


class LimitadorDeCanjes:
    def __init__(
        self,
        maximo_fallidos: int = 5,
        ventana: timedelta = timedelta(hours=1),
        reloj: Reloj = _ahora_utc,
    ) -> None:
        self._maximo = maximo_fallidos
        self._ventana = ventana
        self._reloj = reloj
        self._fallos: dict[tuple[str, str], deque[datetime]] = defaultdict(deque)

    def _purgar(self, puerta: tuple[str, str]) -> deque[datetime]:
        fallos = self._fallos[puerta]
        limite = self._reloj() - self._ventana
        while fallos and fallos[0] <= limite:
            fallos.popleft()
        if not fallos:
            self._fallos.pop(puerta, None)
        return fallos

    def esta_bloqueado(self, canal: str, id_externo: str) -> bool:
        """``True`` si la puerta ya acumuló el máximo de fallos en la ventana."""
        return len(self._purgar((canal, id_externo))) >= self._maximo

    def registrar_fallo(self, canal: str, id_externo: str) -> None:
        puerta = (canal, id_externo)
        self._purgar(puerta)
        self._fallos[puerta].append(self._reloj())

    def reservar(self, canal: str, id_externo: str) -> datetime | None:
        """Reserva un intento ANTES de validar; ``None`` si la puerta está bloqueada.

        Comprobar y registrar es un solo paso sin ``await`` en medio: con updates
        concurrentes, una ráfaga desde una puerta no puede pasar el tope mientras los
        primeros intentos todavía se validan. El intento reservado cuenta como fallo
        hasta que ``liberar`` lo devuelva (canje correcto).
        """
        puerta = (canal, id_externo)
        if len(self._purgar(puerta)) >= self._maximo:
            return None
        marca = self._reloj()
        self._fallos[puerta].append(marca)
        return marca

    def liberar(self, canal: str, id_externo: str, marca: datetime) -> None:
        """Devuelve un intento reservado que terminó bien: no cuenta como fallo."""
        fallos = self._fallos.get((canal, id_externo))
        if fallos is None:
            return
        try:
            fallos.remove(marca)
        except ValueError:
            return  # ya salió de la ventana
        if not fallos:
            self._fallos.pop((canal, id_externo), None)
