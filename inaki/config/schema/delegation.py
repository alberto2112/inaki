"""Bloques ``delegation`` (global) y ``AgentDelegationConfig`` (per-agente).

Sección del schema de configuración. Solo declaraciones: sin I/O ni carga de YAML.
Importá desde ``inaki.config.schema`` (o ``inaki.config``).
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any

from pydantic import model_validator

from inaki.config.schema._base import _ConfigBaseModel

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _warn_grant_workdir() -> None:
    """Una vez por proceso: el bloque se valida en cada capa y por cada agente."""
    logger.warning(
        "delegation.grant_workdir ya no existe y se ignora: cada delegación tiene siempre "
        "su directorio de trabajo. Podés borrar esa línea del YAML."
    )


class DelegationConfig(_ConfigBaseModel):
    """Presupuestos de una llamada delegada: iteraciones y timeout.

    El directorio de trabajo de cada delegación (``<workspace.path del que
    delega>/dwss/<8 caracteres>``) no se configura: lo tiene siempre, y vive lo que el
    registro de la tarea (14 días, o fuera de las últimas 20 terminadas por agente).

    En ``global.yaml`` son los DEFAULTS; cada agente los hereda por el merge y
    los pisa en su propio bloque ``delegation`` (``AgentDelegationConfig``).
    Manda el valor del agente que DELEGA (el caller): el que delega fija el
    presupuesto de la tarea. Declararlos en un sub-agente es un
    error de carga — el sub no delega, así que ahí no tendrían efecto."""

    max_iterations_per_sub: int = 10
    """Vueltas máximas del tool loop que puede gastar UNA llamada delegada.

    Equivalente de ``tools.tool_call_max_iterations`` para el turno one-shot del
    sub-agente, y con default más generoso (10 vs 5): al sub se le delega una
    tarea completa, no un intercambio conversacional. Cuando le queda un 10%
    (mínimo 2) el sub-agente recibe un aviso para que cierre, y si las agota se le
    pide con una llamada extra, sin tools, un informe de lo que tenga: el que delega
    lo recibe marcado como incompleto. Lo fija el agente que
    delega: en ``global.yaml`` es el default, en ``agents/main/<id>/config.yaml`` lo pisa."""

    timeout_seconds: int = 300
    """Presupuesto de reloj de una llamada delegada, en segundos.

    Se aplica como ``asyncio.wait_for`` sobre el turno del sub-agente: al
    vencerse, la delegación se corta y el caller recibe el timeout como
    resultado. Es un techo de tiempo real, independiente de
    ``max_iterations_per_sub``, que cuenta vueltas. No cuenta la
    espera en la cola, y se renueva al reanudar una tarea pausada. Lo fija el agente que
    delega: en ``global.yaml`` es el default, en ``agents/main/<id>/config.yaml`` lo pisa."""

    @model_validator(mode="before")
    @classmethod
    def _drop_grant_workdir(cls, data: Any) -> Any:
        """Ignora ``grant_workdir``, retirado el 2027-01-02, en vez de abortar el arranque.

        No decide nada: desde entonces TODA delegación tiene su directorio de trabajo.
        """
        if not isinstance(data, dict) or "grant_workdir" not in data:
            return data
        _warn_grant_workdir()
        return {k: v for k, v in data.items() if k != "grant_workdir"}


class AgentDelegationConfig(DelegationConfig):
    """Config de delegación por agente: si delega, a quién, y con qué presupuesto."""

    enabled: bool = False
    """Habilita la tool ``delegate`` para ESTE agente. Opt-in.

    Con ``False`` (default) la tool no se registra siquiera: no aparece en los
    schemas y el modelo no puede razonar sobre ella. Encenderlo también inyecta
    al system prompt el bloque de descubrimiento con los agentes disponibles y
    sus tools."""

    allowed_targets: list[str] = []
    """Allow-list de sub-agentes a los que delegar. Lista vacía = todos los disponibles.

    Se INTERSECA con los sub-agentes registrados (``agents/sub/<id>/``):
    nunca amplía el universo, solo lo recorta — un id que no existe se ignora.
    Filtra a la vez los destinos que la tool acepta y los que se anuncian en el
    bloque de descubrimiento del prompt. Si la intersección queda vacía, la tool
    ``delegate`` no se registra."""
