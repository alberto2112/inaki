"""POST JSON a un proveedor LLM: errores uniformes y reintento ante saturación.

Es el ÚNICO camino de red de ``complete()`` en todos los providers: sin él, cada adapter
repetía el mismo bloque y ninguno esperaba ante un 429. Reintentar acá, por request, es lo
barato: un fallo que sube hasta el tool loop mata el turno entero, y con él todas las
iteraciones que ya se hicieron.

Solo se reintenta lo que el servidor rechazó SIN procesar (``_SATURATED``). Un timeout o un
corte de red no: el request pudo haberse procesado, y repetirlo se cobra dos veces.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from inaki.shared.errors import LLMError

logger = logging.getLogger(__name__)

# 429 = límite de uso; 503 = sin capacidad; 529 = "overloaded" de Anthropic.
_SATURATED = frozenset({429, 503, 529})
# Un 429 que esperar no arregla: la cuenta no tiene saldo o llegó a su tope de gasto.
_NO_QUOTA = ("insufficient_quota", "billing_hard_limit_reached")

MAX_RETRIES = 5
MAX_TOTAL_WAIT = 120.0
"""Segundos de espera acumulada por request. Cubre la ventana por minuto de los proveedores;
si el servidor pide más, se falla en el acto en vez de dejar el turno colgado."""
_FIRST_WAIT = 2.0  # sin indicación del servidor: 2, 4, 8, 16, 32

_TRY_AGAIN = re.compile(
    r"try again in\s+(?:(?P<h>\d+)h)?\s*(?:(?P<m>\d+)m(?!s))?\s*(?:(?P<n>\d+(?:\.\d+)?)(?P<unit>ms|s))?",
    re.IGNORECASE,
)

_sleep = asyncio.sleep


def _jitter() -> float:
    """Desfase para que varios sub-agentes frenados a la vez no vuelvan todos juntos."""
    return random.uniform(0.0, 2.0)


def requested_wait(response: httpx.Response) -> float | None:
    """Segundos que pide esperar el servidor: ``Retry-After`` o, si falta, el texto del cuerpo."""
    header = response.headers.get("retry-after", "").strip()
    if header:
        try:
            return max(0.0, float(header))
        except ValueError:
            pass
        try:
            at = parsedate_to_datetime(header)
        except ValueError:
            pass
        else:
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            return max(0.0, (at - datetime.now(timezone.utc)).total_seconds())
    match = _TRY_AGAIN.search(response.text)
    if match is None or not any(match.group("h", "m", "n")):
        return None
    seconds = float(match["n"] or 0)
    if match["unit"] and match["unit"].lower() == "ms":
        seconds /= 1000
    return int(match["h"] or 0) * 3600 + int(match["m"] or 0) * 60 + seconds


def status_error(label: str, response: httpx.Response) -> LLMError:
    """``LLMError`` de una respuesta HTTP de error, con su código y la espera que pide."""
    saturated = response.status_code in _SATURATED
    return LLMError(
        f"{label} HTTP {response.status_code}: {response.text[:500]}",
        status_code=response.status_code,
        retry_after=requested_wait(response) if saturated else None,
    )


def _next_wait(
    response: httpx.Response, asked: float | None, retries: int, waited: float
) -> float | None:
    """Cuánto esperar antes del próximo intento; ``None`` = no reintentar."""
    if response.status_code not in _SATURATED or retries >= MAX_RETRIES:
        return None
    if any(code in response.text for code in _NO_QUOTA):
        return None
    wait = (asked if asked is not None else _FIRST_WAIT * 2**retries) + _jitter()
    return wait if waited + wait <= MAX_TOTAL_WAIT else None


async def post_json(
    label: str,
    url: str,
    payload: dict[str, Any],
    *,
    timeout: float,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """POST de ``payload``; devuelve el JSON de la respuesta. Todo error sale como ``LLMError``.

    El mensaje incluye el tipo de excepción y el timeout: muchas ``httpx.HTTPError``
    (ReadTimeout, ConnectTimeout, RemoteProtocolError) tienen ``__str__`` vacío y, sin esto,
    el operador no puede diagnosticar.
    """
    retries = 0
    waited = 0.0
    extra: dict[str, Any] = {"headers": headers} if headers is not None else {}
    while True:
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, json=payload, **extra)
                resp.raise_for_status()
                return resp.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            error = status_error(label, exc.response)
            wait = _next_wait(exc.response, error.retry_after, retries, waited)
            if wait is None:
                raise error from exc
        except httpx.HTTPError as exc:
            detail = str(exc) or repr(exc)
            raise LLMError(
                f"{label} HTTP error ({type(exc).__name__}, timeout={timeout}s): {detail}"
            ) from exc
        retries += 1
        waited += wait
        # Sin el cuerpo: puede traer texto del usuario o ids de la cuenta (``logs-sin-contenido``).
        logger.warning(
            "%s saturado (HTTP %d): reintento %d/%d en %.1fs",
            label,
            status,
            retries,
            MAX_RETRIES,
            wait,
        )
        await _sleep(wait)
