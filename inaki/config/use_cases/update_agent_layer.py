"""
UpdateAgentLayerUseCase — escribe cambios en la capa de agente.

Gestiona el tri-estado de ``memory.llm.*`` (Inherit / Override / Override-to-null):
- ``TristateValue.INHERIT`` → elimina la clave del YAML (ausente = heredar de global).
- ``TristateValue.OVERRIDE_VALUE`` → escribe el valor explícito.
- ``TristateValue.OVERRIDE_NULL`` → escribe la clave con valor ``null`` explícito.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from inaki.config.ports import LayerName
from inaki.config.use_cases.intent import (
    TristateField,
    TristateValue,
    deep_merge_with_deletions,
    resolve_tristates,
)

if TYPE_CHECKING:
    from inaki.config.ports import IConfigRepository

# Re-exportados desde ``intent`` para no romper imports existentes (los tests
# los toman de acá).
__all__ = ["TristateField", "TristateValue", "UpdateAgentLayerUseCase"]


class UpdateAgentLayerUseCase:
    """
    Actualiza campos en la capa de agente indicada.

    Soporta tri-estado en ``memory.llm.*``: si el caller pasa un
    ``TristateField`` para un sub-campo de ``memory.llm``, el use case
    lo resuelve correctamente (INHERIT = eliminar clave; OVERRIDE_NULL =
    escribir ``null`` explícito).
    """

    def __init__(self, repo: "IConfigRepository") -> None:
        self._repo = repo

    def execute(
        self,
        agent_id: str,
        changes: dict[str, Any],
        layer: LayerName = LayerName.AGENT,
    ) -> None:
        """
        Aplica ``cambios`` en la capa ``layer`` del agente ``agent_id``.

        Args:
            agent_id: Id del agente cuya capa se modifica.
            cambios: Dict con los campos a actualizar.
                     Los valores pueden ser ``TristateField`` para campos
                     bajo ``memory.llm.*`` que usan tri-estado.
            layer: Solo capas de agente son válidas: ``AGENT`` o ``SUB_AGENT``.

        Raises:
            ValueError: Si se pasa una capa global.
        """
        if layer not in (LayerName.AGENT, LayerName.SUB_AGENT):
            raise ValueError(
                f"UpdateAgentLayerUseCase solo acepta capas de agente, recibió: {layer!r}"
            )

        current_data = self._repo.read_layer(layer, agent_id=agent_id)
        resolved_data = resolve_tristates(changes)
        new_data = deep_merge_with_deletions(current_data, resolved_data)
        self._repo.write_layer(layer, new_data, agent_id=agent_id)
