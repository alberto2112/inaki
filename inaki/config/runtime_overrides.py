"""Overrides de config EN MEMORIA — la capa que ``config set`` apila sobre los YAML.

Dominio puro del módulo config: sin I/O. El store es una lista ORDENADA de
entradas; cada una es una mini-capa que se materializa con el motor único de
merge (``inaki/config/merge.py``), así que la semántica es la de dos capas YAML:
dict ⊕ dict funde, lista reemplaza, ``None`` pisa, y cambiar de forma entre
entradas es ``ConfigError``. No hay un segundo merge.

El store NUNCA toca disco: vive en el proceso y sobrevive al loop de reload del
daemon (que reconstruye todo lo demás). Un ``/reload`` manual lo vacía
(``discard_all``), un reinicio del servicio o un reload fallido lo pierden.
Persistir es editar la capa YAML (``inaki config web``).

Concurrencia: todas las operaciones son síncronas. Sin ``await`` entre ``con`` y
``add``, dos ``config set`` concurrentes se serializan solos en el event loop.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from inaki.config.merge import deep_merge
from inaki.config.use_cases.show_effective import flatten

__all__ = [
    "PendingWarning",
    "Target",
    "OverrideEntry",
    "RuntimeOverrides",
    "nest",
    "target_of",
]

Target = Literal["global", "agente"]


def target_of(path: str) -> Target:
    """A qué capa va un path: la del agente si el schema del agente declara su bloque raíz.

    Se deriva del schema, no de una lista: ``llm``, ``tools``, ``memories``… los
    declara ``AgentConfig`` (van al agente del turno); ``user``, ``scheduler``,
    ``app``, ``knowledge``… son ``GlobalConfig``-only (afectan a todo el arnés).
    En un bloque mixto (``photos``) decide el segundo segmento: ``photos.scene`` es
    del agente, ``photos.faces`` del arnés (``global_only_fields``). En la capa
    del agente, un campo del arnés abortaría la carga.
    """
    from inaki.config import AgentConfig
    from inaki.config.loader import global_only_fields

    root, _, rest = path.partition(".")
    if root not in AgentConfig.model_fields:
        return "global"
    field = rest.split(".", 1)[0]
    return "global" if field in global_only_fields(root) else "agente"


def nest(path: str, value: Any) -> dict[str, Any]:
    """``("llm.model", "x")`` → ``{"llm": {"model": "x"}}``."""
    node: Any = value
    for key in reversed(path.split(".")):
        node = {key: node}
    return node


@dataclass(frozen=True)
class OverrideEntry:
    """Un ``set`` aceptado: un path con su valor, dirigido a una capa.

    ``agent_id`` es el agente dueño de la entrada cuando ``destino == "agente"``
    y ``None`` cuando es global. Mezclar las dos cosas es un error de programa
    (``ValueError``), no de config: el use case deriva el destino con
    ``target_of`` y construye la entrada con ``para``.
    """

    target: Target
    agent_id: str | None
    path: str
    value: Any

    def __post_init__(self) -> None:
        if any(not segment for segment in self.path.split(".")):
            raise ValueError(f"path inválido para un override de runtime: {self.path!r}")
        if self.target == "agente" and not self.agent_id:
            raise ValueError("una entrada con destino 'agente' necesita agent_id")
        if self.target == "global" and self.agent_id is not None:
            raise ValueError("una entrada con destino 'global' no lleva agent_id")
        # Copia defensiva: el llamador puede seguir mutando el dict que pasó.
        object.__setattr__(self, "value", copy.deepcopy(self.value))

    @classmethod
    def for_target(cls, agent_id: str, path: str, value: Any) -> OverrideEntry:
        """Entrada para ``path`` pedida desde el agente ``agent_id``, con destino derivado del schema."""
        target = target_of(path)
        return cls(
            target=target,
            agent_id=agent_id if target == "agente" else None,
            path=path,
            value=value,
        )


@dataclass(frozen=True)
class PendingWarning:
    """Una línea que hay que mandar al chat que pidió el cambio cuando el daemon vuelva."""

    agent_id: str
    channel: str
    chat_id: str
    text: str


class RuntimeOverrides:
    """Pila ordenada de overrides en memoria, más los avisos pendientes de entregar."""

    def __init__(self) -> None:
        self._entries: list[OverrideEntry] = []
        self._warnings: list[PendingWarning] = []

    # -- escritura ---------------------------------------------------------

    def with_(self, entry: OverrideEntry) -> RuntimeOverrides:
        """Copia con ``entrada`` agregada. PURA: sirve para validar un candidato sin comprometerlo."""
        candidate = RuntimeOverrides()
        candidate._entries = [*self._entries, entry]
        return candidate

    def add(self, entry: OverrideEntry, warning: PendingWarning | None) -> None:
        """Compromete ``entrada`` (y su aviso) tras haberla validado.

        Raises:
            ConfigError: si la entrada cambia de forma contra las ya apiladas. El
                store queda intacto: nunca guarda un estado que no se pueda
                materializar.
        """
        candidate = self.with_(entry)
        candidate.global_layer()
        candidate.layers_per_agent()
        self._entries = candidate._entries
        if warning is not None:
            self._warnings.append(warning)

    def discard_all(self) -> list[str]:
        """Vacía entradas y avisos; devuelve una línea por entrada descartada, en orden.

        Es lo que hace el ``/reload`` manual: el cambio no se aplicó, así que el
        aviso de éxito que esperaba tampoco corresponde.
        """
        lines = [f"{e.agent_id or 'global'}: {e.path} = {e.value!r}" for e in self._entries]
        self._entries = []
        self._warnings = []
        return lines

    def take_warnings(self) -> list[PendingWarning]:
        """Devuelve los avisos pendientes y los vacía (cada uno se entrega una vez)."""
        warnings, self._warnings = self._warnings, []
        return warnings

    # -- lectura: lo que consume el loader ----------------------------------

    def global_layer(self) -> dict[str, Any]:
        """Capa de las entradas ``GlobalConfig``-only, lista para ``load_global_config``."""
        return self._materialize(e for e in self._entries if e.target == "global")

    def agent_layer(self, agent_id: str) -> dict[str, Any]:
        """Capa de las entradas del agente ``agent_id`` (``{}`` si no tiene)."""
        return self._materialize(
            e for e in self._entries if e.target == "agente" and e.agent_id == agent_id
        )

    def layers_per_agent(self) -> dict[str, dict[str, Any]]:
        """Una capa por cada agente que tiene entradas."""
        ids = dict.fromkeys(
            e.agent_id for e in self._entries if e.target == "agente" and e.agent_id
        )
        return {agent_id: self.agent_layer(agent_id) for agent_id in ids}

    def paths_runtime(self, agent_id: str) -> frozenset[str]:
        """Hojas pisadas que ve el agente: las suyas más las globales.

        Es lo que lee la tool ``config`` para marcar el origen ``runtime``.
        """
        layers = (self.global_layer(), self.agent_layer(agent_id))
        # `aplanar({})` devuelve una hoja con clave vacía: una capa sin entradas no aporta nada.
        return frozenset(path for layer in layers if layer for path in flatten(layer))

    # -- internos ------------------------------------------------------------

    @staticmethod
    def _materialize(entries: Iterable[OverrideEntry]) -> dict[str, Any]:
        """Apila las entradas en orden con ``deep_merge`` y devuelve una copia profunda.

        ``deep_merge`` pone por referencia el valor de la entrada cuando la clave no
        está en la base, y ``load_global_config`` MUTA el dict mergeado
        (``knowledge_raw.pop("sources")``): sin la copia, cargar vaciaría el store.
        """
        layer: dict[str, Any] = {}
        for entry in entries:
            layer = deep_merge(layer, nest(entry.path, entry.value))
        return copy.deepcopy(layer)
