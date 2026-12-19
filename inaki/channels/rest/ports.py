"""Interfaces estructurales que el admin REST necesita de los runtimes.

Declaradas acá (el consumidor define lo que requiere) para que el admin server
no importe ``inaki.app.runtime``. El ``AgentRuntime`` / ``HarnessRuntime``
reales las satisfacen por duck-typing — la dirección hexagonal queda intacta
(un canal NO importa el composition root).

``agent_config`` y ``tools`` se exponen como ``@property`` read-only a propósito:
el atributo concreto es un subtipo (``AgentConfig`` / ``ToolRegistry``) y un
miembro de Protocol mutable sería invariante, rechazando el subtipo. Read-only
los hace covariantes.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
    from inaki.kernel.ports.scope_registry_port import IScopeRegistry
    from inaki.kernel.ports.tool_port import IToolExecutor
    from inaki.kernel.conversation_history import ConversationHistory
    from inaki.kernel.run_agent import RunAgentUseCase
    from inaki.memory.use_cases.consolidate_memory import ConsolidateMemoryUseCase


class _HasChannels(Protocol):
    """Subset estructural de ``AgentConfig``.

    Los valores de ``channels`` son los modelos ya validados del schema; el
    admin no los importa (los canales son independientes entre sí y el REST no
    conoce el de Telegram), así que declara acá la forma que consume.
    """

    channels: dict[str, Any]


class AdminAgentRuntime(Protocol):
    """Lo que los routers del admin acceden de un ``AgentRuntime`` resuelto."""

    run_agent: RunAgentUseCase
    history: ConversationHistory
    consolidate_memory: ConsolidateMemoryUseCase | None
    scope_registry: IScopeRegistry
    channel_outbound_registry: ChannelOutboundRegistry

    @property
    def agent_config(self) -> _HasChannels: ...

    @property
    def tools(self) -> IToolExecutor: ...


class AdminHarness(Protocol):
    """Lo que ``create_admin_app`` recibe — el resto se accede vía ``app.state`` (Any)."""

    agents: Mapping[str, AdminAgentRuntime]


class AdminBackup(Protocol):
    """Lo que ``/admin/backup`` necesita del ``BackupService`` del composition root.

    Solo los binarios y lo que lleva una contraseña: estado y cancelación van por la
    tool ``backup`` (``POST /admin/tool/invoke``), la misma lógica sin duplicarla.
    """

    async def export(
        self, fields: Mapping[str, object], *, password: str | None = None
    ) -> dict[str, object]: ...

    def download(self, job_id: str) -> Path | None: ...
