"""Capas de config tal como las ve el runtime: sin lo que la carga tolerante ignora.

Lo usan las VISTAS de config. Sobre los YAML crudos mostrarían como efectivo un valor que
el proceso no usa (``borde-de-config``). El carril de edición sigue leyendo el repo crudo:
reescribir una capa no puede borrarle al operador lo que escribió.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from inaki.config.loader import global_only_by_block
from inaki.config.ports import LayerName
from inaki.config.tolerance import ConfigIssues, UnsafeDefaultError, repair_agent, repair_global

if TYPE_CHECKING:
    from inaki.config.ports import IConfigRepository


class RepairedLayers:
    """``ILayerReader`` sobre un repositorio."""

    def __init__(self, repo: IConfigRepository) -> None:
        self._repo = repo

    def layer_exists(self, layer: LayerName, agent_id: str | None = None) -> bool:
        return self._repo.layer_exists(layer, agent_id=agent_id)

    def read_layer(self, layer: LayerName, agent_id: str | None = None) -> dict:
        raw = self._repo.read_layer(layer, agent_id=agent_id)
        issues = ConfigIssues()
        try:
            if layer is LayerName.GLOBAL:
                return repair_global(raw, "", issues)
            return repair_agent(
                raw,
                "",
                issues,
                base={},
                global_only=global_only_by_block(),
                is_sub=layer is LayerName.SUB_AGENT,
            )
        except UnsafeDefaultError:
            # No arranca: no hay config efectiva. La UI tiene que mostrar el valor a corregir.
            return raw
