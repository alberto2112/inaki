"""GestionarOverridesUseCase — aceptar un override de runtime (``config set``) o rechazarlo.

Es el cerebro de la tool ``config set``: decide si un cambio se acepta, se compromete
en el store EN MEMORIA y pide el reload que lo aplica. No toca disco, no muta ningún
objeto de config (los providers y los Settings VO reciben sus valores al construirse):
el cambio vive en ``RuntimeOverrides`` y lo aplica el re-bootstrap del daemon.

Las reglas, en el orden en que se evalúan:

1. **Reload manual pendiente** — descarta todo el store; un ``set`` ahora se perdería.
2. **Denylist** — un path es fijo si el SCHEMA lo dice (``fixed_paths``, inyectado). Se
   compara por igualdad exacta, por descendencia en cualquiera de los dos sentidos
   (pisar un ancestro que CONTIENE algo fijo es tan grave como pisar el fijo) y con
   ``*`` para las claves que pone el operador. Más la red por nombre de hoja de
   ``is_secret_path`` (``token``, ``password``, ``*_key``).
3. **Path conocido** — contra la config efectiva; si no, sugerencias.
4. **Validación con el loader del arranque** — ``validate`` (inyectado, lo arma el
   wiring) devuelve la config efectiva del agente o levanta. Se corre sobre el store
   ACTUAL (¿carga el disco hoy?) y sobre el candidato (¿carga con el cambio?).
5. **No-op** — si el valor pedido ya es el EFECTIVO (comparado sobre valores
   validados), no se guarda nada ni se pide reload.

El use case no conoce el loader ni los adapters (regla hexagonal): ``validate`` y
``fixed_paths`` llegan inyectados. Todo es SÍNCRONO a propósito: sin ``await`` entre
leer y comprometer, dos ``set`` concurrentes se serializan solos en el event loop.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from inaki.config.boundary import operator_errors
from inaki.config.ports import IReloadRequester
from inaki.config.runtime_overrides import (
    PendingWarning,
    OverrideEntry,
    RuntimeOverrides,
    nest,
)
from inaki.config.use_cases.runtime_config import RuntimeConfigUseCase
from inaki.config.use_cases.show_effective import flatten, is_secret_path
from inaki.shared.errors import ConfigError

__all__ = [
    "ConstructionRejectedError",
    "SetStatus",
    "ManageOverridesUseCase",
    "RejectionReason",
    "SetResult",
]


class ConstructionRejectedError(ConfigError):
    """Los adapters de LLM/embedding no se pueden construir con esta config.

    Lo levanta el ``validate`` del wiring cuando la etapa 2 (``verify`` de las
    factories) rechaza lo que el loader aceptó: un provider inexistente o una
    credencial faltante. Es un ``ConfigError`` (el operador lo corrige), pero con
    tipo propio para que el rechazo diga QUÉ etapa falló.
    """


class SetStatus(str, Enum):
    ACCEPTED = "aceptado"
    NO_CHANGE = "sin_cambio"
    REJECTED = "rechazado"


class RejectionReason(str, Enum):
    RELOAD_MANUAL = "reload_manual"
    FIXED_PATH = "path_fijo"
    UNKNOWN_PATH = "path_desconocido"
    INVALID_CONFIG = "config_invalida"
    CONSTRUCTION_REJECTED = "construccion_rechazada"
    BROKEN_DISK = "disco_roto"


@dataclass(frozen=True)
class SetResult:
    """Veredicto de un ``set``. La tool lo traduce al texto que lee el LLM."""

    status: SetStatus
    path: str
    value: Any = None
    """Valor efectivo tras el cambio (ya validado/coercionado). Solo si no fue rechazado."""
    previous: Any = None
    """Valor efectivo antes del cambio."""
    reason: RejectionReason | None = None
    detail: str = ""
    """Qué precisa el motivo: el path fijo, o el mensaje del error de config."""
    suggestions: tuple[str, ...] = ()


def _coincide(leaf: str, pattern: str) -> bool:
    """``hoja`` y ``patron`` se solapan: iguales, o uno cuelga del otro. ``*`` comodín por segmento."""
    a, b = leaf.split("."), pattern.split(".")
    return all(p == "*" or p == s for s, p in zip(a, b))


def _under(flat: dict[str, Any], path: str) -> dict[str, Any]:
    """Las hojas de ``flat`` que son ``path`` o cuelgan de él."""
    return {k: v for k, v in flat.items() if k == path or k.startswith(f"{path}.")}


class ManageOverridesUseCase:
    """Acepta o rechaza un ``set`` de runtime para UN agente.

    Args:
        agent_id: El agente dueño de la tool; los campos per-agente se guardan para él.
        overrides: El store en memoria (lo posee el composition root y sobrevive al reload).
        reloader: Quien pide el reload que aplica (Protocol: ``config`` no importa ``app``).
        validar: ``(candidato) -> config efectiva del agente (dict anidado)``. Corre el
            MISMO loader del arranque y la verificación de adapters; levanta
            ``ConfigError``/``ValidationError`` si algo no carga.
        paths_fijos: Patrones que ``config set`` no puede tocar (``paths_fixed_at_runtime()``).
    """

    def __init__(
        self,
        *,
        agent_id: str,
        overrides: RuntimeOverrides,
        reloader: IReloadRequester,
        validate: Callable[[RuntimeOverrides], dict[str, Any]],
        fixed_paths: frozenset[str],
    ) -> None:
        self._agent_id = agent_id
        self._overrides = overrides
        self._reloader = reloader
        self._validate = validate
        self._fixed_paths = fixed_paths

    def set(
        self,
        path: str,
        value: Any,
        warning_for: tuple[str, str] | None = None,
    ) -> SetResult:
        """Valida y, si corresponde, compromete ``path = valor`` y pide el reload.

        Args:
            aviso_a: ``(canal, chat_id)`` del chat que lo pidió, para avisarle cuando el
                daemon vuelva. ``None`` si no hay chat al que avisar (invocación admin, REST/CLI).
        """
        if self._reloader.mode == "descartar":
            return self._rejection(path, RejectionReason.RELOAD_MANUAL)

        segments = path.split(".")
        if not path or any(not s for s in segments):
            return self._rejection(path, RejectionReason.UNKNOWN_PATH)

        if self._is_fixed(path, value):
            return self._rejection(path, RejectionReason.FIXED_PATH, detail=path)

        try:
            actual = self._validate(self._overrides)
        except operator_errors() as exc:
            return self._rejection(path, RejectionReason.BROKEN_DISK, detail=str(exc))

        current_flat = flatten(actual)
        if not _under(current_flat, path):
            suggestions = RuntimeConfigUseCase(actual).suggestions(path)
            return self._rejection(path, RejectionReason.UNKNOWN_PATH, suggestions=suggestions)

        entry = OverrideEntry.for_target(self._agent_id, path, value)
        try:
            new_value = self._validate(self._overrides.with_(entry))
        except ConstructionRejectedError as exc:
            return self._rejection(path, RejectionReason.CONSTRUCTION_REJECTED, detail=str(exc))
        except operator_errors() as exc:
            return self._rejection(path, RejectionReason.INVALID_CONFIG, detail=str(exc))

        new_flat = flatten(new_value)
        previous = self._value_at(current_flat, path, value)
        effective = self._value_at(new_flat, path, value)
        if _under(current_flat, path) == _under(new_flat, path):
            return SetResult(SetStatus.NO_CHANGE, path, value=effective, previous=previous)

        warning = None
        if warning_for is not None:
            channel, chat_id = warning_for
            warning = PendingWarning(
                agent_id=self._agent_id,
                channel=channel,
                chat_id=chat_id,
                text=(
                    f"Volví con el cambio aplicado: {path} = {effective!r}. "
                    "Se pierde con /reload o reinicio."
                ),
            )
        # Síncrono hasta acá: nadie se coló entre `con` y `add`.
        self._overrides.add(entry, warning)
        self._reloader.request_reload_to_apply()
        return SetResult(SetStatus.ACCEPTED, path, value=effective, previous=previous)

    # -- internos ------------------------------------------------------------

    def _is_fixed(self, path: str, value: Any) -> bool:
        """Alguna hoja del valor pedido se solapa con un patrón fijo, o huele a credencial."""
        for leaf in flatten(nest(path, value)):
            if is_secret_path(leaf, frozenset()):
                return True
            if any(_coincide(leaf, pattern) for pattern in self._fixed_paths):
                return True
        return False

    @staticmethod
    def _value_at(flat: dict[str, Any], path: str, requested_item: Any) -> Any:
        """Valor de la hoja ``path``; si nombra un bloque, el dict de las hojas que ``pedido`` toca.

        Un mapa cambia solo las claves dadas, así que se reporta solo eso: ``llm =
        {provider, model}`` no arrastra la temperatura ni el timeout que nadie pidió.
        """
        if path in flat:
            return flat[path]
        touched = tuple(flatten(nest(path, requested_item)))
        prefix = f"{path}."
        return {
            k[len(prefix) :]: v
            for k, v in flat.items()
            if any(k == t or k.startswith(f"{t}.") for t in touched)
        }

    @staticmethod
    def _rejection(
        path: str,
        reason: RejectionReason,
        *,
        detail: str = "",
        suggestions: list[str] | None = None,
    ) -> SetResult:
        return SetResult(
            SetStatus.REJECTED,
            path,
            reason=reason,
            detail=detail,
            suggestions=tuple(suggestions or ()),
        )
