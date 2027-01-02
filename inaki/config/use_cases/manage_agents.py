"""ManageAgentsUseCase — crear y borrar agentes dejando en disco solo lo que arranca.

Envuelve ``CreateAgentUseCase`` y ``DeleteAgentUseCase`` (que escriben y borran
sin preguntar) en ``validated_write``: crear un agente que el loader rechaza
no deja fichero; borrar uno que rompe la carga lo restaura.

Guard propio, porque el loader NO lo vigila: no se borra el agente que
``app.default_agent`` nombra. Sin él, el borrado pasa la validación y el
próximo ``inaki`` muere con un error que no dice por qué.

Lo que se borra es el YAML (credenciales incluidas). Los datos del agente
(``history.db``, memoria, memoria caliente en ``people/``/``groups/``) no se tocan: borrar datos no es una
operación de config.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Hashable
from typing import TYPE_CHECKING, Any

from inaki.config.ports import UndeletableLayerError, LayerName
from inaki.config.use_cases.apply_changes import validated_write
from inaki.config.use_cases.create_agent import CreateAgentUseCase
from inaki.config.use_cases.delete_agent import DeleteAgentUseCase
from inaki.shared.errors import InakiError

if TYPE_CHECKING:
    from inaki.config.ports import IConfigRepository


class EntityInUseError(InakiError):
    """No se puede borrar: otra parte de la config la referencia. El mensaje dice quién."""


class ManageAgentsUseCase:
    def __init__(
        self, repo: IConfigRepository, validate: Callable[[], Collection[Hashable] | None]
    ) -> None:
        self._repo = repo
        self._validate = validate

    def create(
        self,
        agent_id: str,
        name: str,
        *,
        description: str = "",
        system_prompt: str = "",
        sub_agent: bool = False,
        template_extra: dict[str, Any] | None = None,
    ) -> None:
        """Crea la carpeta del agente (o del sub-agente) y valida; si el loader rechaza, no queda nada.

        Raises:
            AgentYaExisteError: el id ya está ocupado.
            ConfigInvalidaError: el loader rechazó el resultado (fichero borrado).
        """
        layer = LayerName.SUB_AGENT if sub_agent else LayerName.AGENT
        with validated_write(self._repo, self._validate, layer, agent_id):
            CreateAgentUseCase(self._repo).execute(
                agent_id,
                name,
                description=description,
                system_prompt=system_prompt,
                template_extra=template_extra,
                layer=layer,
            )

    def delete(self, agent_id: str, *, sub_agent: bool = False) -> None:
        """Borra la carpeta del agente y valida; si el loader rechaza, la carpeta vuelve.

        Raises:
            AgentNotFoundError: no existe.
            EntidadEnUsoError: es el ``app.default_agent``, o su carpeta tiene algo
                más que su config (p. ej. un ``ext/``).
            ConfigInvalidaError: el loader rechazó el resultado (YAML restaurado).
        """
        layer = LayerName.SUB_AGENT if sub_agent else LayerName.AGENT
        if not sub_agent:
            app_cfg = self._repo.read_layer(LayerName.GLOBAL).get("app") or {}
            if app_cfg.get("default_agent") == agent_id:
                raise EntityInUseError(
                    f"'{agent_id}' es el app.default_agent: elegí otro default antes de borrarlo."
                )
        try:
            with validated_write(self._repo, self._validate, layer, agent_id):
                DeleteAgentUseCase(self._repo).execute(agent_id, layer=layer)
        except UndeletableLayerError as exc:
            raise EntityInUseError(str(exc)) from exc
