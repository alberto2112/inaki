"""
CreateAgentUseCase — crea un nuevo agente desde una plantilla mínima.

Valida que el id sea único. Si ya existe, lanza ``AgentAlreadyExistsError``
sin modificar ningún archivo.

Crea la carpeta del agente (``SOUL.md`` + ``config.yaml``) con los valores del template.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from inaki.config.ports import LayerName
from inaki.shared.errors import AgentAlreadyExistsError

if TYPE_CHECKING:
    from inaki.config.ports import IConfigRepository

# Plantilla mínima para un agente nuevo.
# El caller puede pasar ``template_extra`` para enriquecer los campos.
_TEMPLATE_BASE: dict[str, Any] = {
    "id": "",
    "name": "",
    "description": "",
    "system_prompt": "Sos un asistente de IA.",
}


class CreateAgentUseCase:
    """
    Crea la carpeta del agente con una plantilla mínima.

    Las credenciales del agente (token de Telegram, etc.) van a su ``config.yaml``.
    """

    def __init__(self, repo: "IConfigRepository") -> None:
        self._repo = repo

    def execute(
        self,
        agent_id: str,
        name: str,
        description: str = "",
        system_prompt: str = "",
        template_extra: dict[str, Any] | None = None,
        layer: LayerName = LayerName.AGENT,
    ) -> None:
        """
        Crea el agente si el id es único.

        Args:
            agent_id: Id único del agente (slug, sin espacios).
            nombre: Nombre legible del agente.
            descripcion: Descripción breve (opcional).
            system_prompt: System prompt inicial (opcional).
            template_extra: Campos adicionales a mezclar en el YAML generado.
            layer: Capa de destino. ``AGENT`` (default) crea un agente regular;
                ``SUB_AGENT`` crea un sub-agente en ``agents/sub/``.

        Raises:
            ValueError: Si ``layer`` no es ``AGENT`` ni ``SUB_AGENT``.
            AgentYaExisteError: Si el archivo del agente ya existe.
        """
        if layer not in (LayerName.AGENT, LayerName.SUB_AGENT):
            raise ValueError(
                f"CreateAgentUseCase solo acepta AGENT o SUB_AGENT, recibió: {layer!r}"
            )

        if self._repo.layer_exists(layer, agent_id=agent_id):
            raise AgentAlreadyExistsError(agent_id)

        data: dict[str, Any] = {
            **_TEMPLATE_BASE,
            "id": agent_id,
            "name": name,
            "description": description,
            "system_prompt": system_prompt or _TEMPLATE_BASE["system_prompt"],
        }
        if template_extra:
            data.update(template_extra)

        self._repo.write_layer(layer, data, agent_id=agent_id)
