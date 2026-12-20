"""Compuerta del primer arranque: un código de un solo uso abre UNA sesión de navegador.

El servidor de primer arranque escucha en toda la red sin credenciales configuradas
(todavía no hay config que las guarde), así que lo único que separa a un vecino de la
página que acepta la API key es este código, que solo ve quien mira la terminal o el
log del proceso.

Reglas:

- El código se anuncia (terminal/log) al nacer y cada vez que rota.
- Canjearlo bien devuelve un token de sesión y CONSUME el código: no hay segundo canje.
- ``max_attempts`` fallos seguidos rotan el código y cierran la entrada ``lock_seconds``:
  sin eso, seis dígitos se adivinan por fuerza bruta.
"""

from __future__ import annotations

import hmac
import secrets
import time
from collections.abc import Callable

CODE_LENGTH = 6


class GateError(Exception):
    """Base de los rechazos de la compuerta."""


class WrongCode(GateError):
    def __init__(self, remaining: int) -> None:
        super().__init__(f"Código incorrecto. Quedan {remaining} intentos.")
        self.remaining = remaining


class GateLocked(GateError):
    def __init__(self, seconds: int) -> None:
        super().__init__(
            f"Demasiados intentos. Hay un código nuevo en la terminal; espera {seconds} s."
        )
        self.seconds = seconds


class CodeAlreadyUsed(GateError):
    def __init__(self) -> None:
        super().__init__(
            "El código ya se usó en otro navegador. Reinicia Inaki para obtener uno nuevo."
        )


class SetupGate:
    def __init__(
        self,
        *,
        announce: Callable[[str], None],
        max_attempts: int = 5,
        lock_seconds: int = 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._announce = announce
        self._max_attempts = max_attempts
        self._lock_seconds = lock_seconds
        self._clock = clock
        self._failures = 0
        self._locked_until = 0.0
        self._session: str | None = None
        self._code = ""
        self._rotate()

    @property
    def code(self) -> str:
        return self._code

    def _rotate(self) -> None:
        previous = self._code
        while self._code == previous:
            self._code = f"{secrets.randbelow(10**CODE_LENGTH):0{CODE_LENGTH}d}"
        self._announce(self._code)

    def redeem(self, attempt: str) -> str:
        """Canjea el código por un token de sesión.

        Raises:
            CodeAlreadyUsed: ya hay una sesión abierta.
            GateLocked: entrada cerrada por intentos fallidos.
            WrongCode: no coincide.
        """
        if self._session is not None:
            raise CodeAlreadyUsed()
        remaining_lock = self._locked_until - self._clock()
        if remaining_lock > 0:
            raise GateLocked(int(remaining_lock) + 1)
        digits = "".join(c for c in attempt if c in "0123456789")  # isdigit acepta "²"
        if hmac.compare_digest(digits, self._code):
            self._session = secrets.token_urlsafe(32)
            return self._session
        self._failures += 1
        if self._failures >= self._max_attempts:
            self._failures = 0
            self._locked_until = self._clock() + self._lock_seconds
            self._rotate()
            raise GateLocked(self._lock_seconds)
        raise WrongCode(self._max_attempts - self._failures)

    def is_session(self, token: str | None) -> bool:
        if not token or self._session is None:
            return False
        return hmac.compare_digest(token.encode(), self._session.encode())
