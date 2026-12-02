"""Lo que el canal necesita del exterior, como interfaces estructurales.

El canal NO importa el composition root ni ``inaki.identity``: declara acá la forma
mínima de lo que consume y el ``AgentRuntime`` real la satisface por duck-typing.
"""

from __future__ import annotations

from typing import Protocol


class ConfigDeAgente(Protocol):
    """Subset de ``AgentConfig`` que el canal expone a la app."""

    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def description(self) -> str: ...


class AgenteAlcanzable(Protocol):
    """Lo que el canal lee de un ``AgentRuntime`` que declara ``channels.android``."""

    @property
    def agent_config(self) -> ConfigDeAgente: ...
