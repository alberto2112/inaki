"""Lo que el canal necesita del exterior, como interfaces estructurales.

El canal NO importa el composition root ni ``inaki.identity``: declara acá la forma
mínima de lo que consume y el ``AgentRuntime`` real la satisface por duck-typing.
"""

from __future__ import annotations

from typing import Protocol

from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.kernel.ports.scope_registry_port import IScopeRegistry
from inaki.shared.message import Message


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

    @property
    def history_store(self) -> HistorialPaginable: ...

    @property
    def run_agent(self) -> RunAgentUseCase: ...

    @property
    def scope_registry(self) -> IScopeRegistry: ...

    @property
    def history(self) -> ConversationHistory: ...


class HistorialPaginable(Protocol):
    """Lectura paginada del historial de una conversación (``IHistoryStore.load_page``)."""

    async def load_page(
        self,
        agent_id: str,
        channel: str,
        chat_id: str,
        before_id: int | None,
        limit: int,
    ) -> list[tuple[int, Message]]: ...
