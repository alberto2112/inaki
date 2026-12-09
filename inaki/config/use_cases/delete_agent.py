"""
DeleteAgentUseCase — elimina la capa de un agente.

``execute(agent_id)`` elimina la carpeta ``agents/main/<id>/`` (o
``agents/sub/<id>/``): ``SOUL.md`` y ``config.yaml``, credenciales incluidas.
Una carpeta con algo más (un ``ext/``) no se borra: ver ``delete_layer``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from inaki.config.ports import LayerName
from inaki.shared.errors import AgentNotFoundError

if TYPE_CHECKING:
    from inaki.config.ports import IConfigRepository


class DeleteAgentUseCase:
    """Elimina la carpeta de config de un agente."""

    def __init__(self, repo: "IConfigRepository") -> None:
        self._repo = repo

    def execute(self, agent_id: str, layer: LayerName = LayerName.AGENT) -> None:
        """
        Elimina la carpeta del agente, credenciales incluidas.

        Args:
            agent_id: Id del agente a eliminar.
            layer: Capa a eliminar. ``AGENT`` (default) para un agente regular;
                ``SUB_AGENT`` para un sub-agente.

        Raises:
            ValueError: Si ``layer`` no es ``AGENT`` ni ``SUB_AGENT``.
            AgentNotFoundError: Si el archivo del agente no existe.
        """
        if layer not in (LayerName.AGENT, LayerName.SUB_AGENT):
            raise ValueError(
                f"DeleteAgentUseCase solo acepta AGENT o SUB_AGENT, recibió: {layer!r}"
            )
        if not self._repo.layer_exists(layer, agent_id=agent_id):
            raise AgentNotFoundError(f"Agente '{agent_id}' no encontrado.")
        self._repo.delete_layer(layer, agent_id=agent_id)
