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

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from inaki.kernel.conversation_history import ConversationHistory
    from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
    from inaki.kernel.ports.channel_port import IChannel
    from inaki.kernel.ports.scope_registry_port import IScopeRegistry
    from inaki.kernel.ports.tool_port import IToolExecutor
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

    @property
    def channels(self) -> Sequence[IChannel]: ...


class AdminBackup(Protocol):
    """Lo que ``/admin/backup`` necesita del ``BackupService`` del composition root.

    Solo los binarios y lo que lleva una contraseña: estado y cancelación van por la
    tool ``backup`` (``POST /admin/tool/invoke``), la misma lógica sin duplicarla.
    """

    async def export(
        self, fields: Mapping[str, object], *, password: str | None = None
    ) -> dict[str, object]: ...

    def download(self, job_id: str) -> Path | None: ...


class FirstRunError(Exception):
    """Un paso del primer arranque falló por algo que la PERSONA puede corregir.

    El mensaje va tal cual a la página: en español y sin jerga."""


class FirstRun(Protocol):
    """Lo que la página de primer arranque necesita del composition root.

    El router solo traduce HTTP; quién escribe config, da de alta al operador o baja el
    modelo lo decide la implementación (``inaki.app.first_run``)."""

    def providers(self) -> list[dict[str, Any]]:
        """Proveedores de IA que se ofrecen: ``id``, ``label``, ``hint``, ``needs_key``,
        ``model`` sugerido y ``base_url`` por defecto (o ``None``)."""
        ...

    async def test_llm(
        self, *, provider: str, api_key: str | None, base_url: str | None, model: str
    ) -> None:
        """Hace UNA llamada real al proveedor. Levanta ``FirstRunError`` si no responde."""
        ...

    async def test_embedding(
        self,
        *,
        embedding: dict[str, Any],
        provider: str,
        api_key: str | None,
        base_url: str | None,
    ) -> None:
        """Hace UNA llamada real al servidor de embeddings (``provider``, ``api_key`` y
        ``base_url`` son los de la IA, por si comparten entrada). ``FirstRunError`` si falla."""
        ...

    async def finish(
        self,
        *,
        provider: str,
        api_key: str | None,
        base_url: str | None,
        model: str,
        agent_name: str,
        tone: str,
        user_name: str,
        host: str,
        embedding: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Escribe la config, crea el agente y el operador y devuelve el resumen con el
        emparejado (ver ``pairing``). ``host`` es el nombre con el que el navegador llegó.
        ``embedding`` es ``None`` para el modelo local (que hay que descargar) o un servidor
        remoto ``{provider, base_url, api_key, model}``, que ahorra la descarga.
        Idempotente: una segunda llamada devuelve el mismo resultado."""
        ...

    def pairing(self, address: str) -> dict[str, Any]:
        """QR de emparejado para ``address``: ``address``, ``qr_svg``, ``token`` y
        ``fingerprint``. Levanta ``FirstRunError`` si ``finish`` no corrió todavía."""
        ...

    def tones(self) -> list[str]: ...

    def start_model_download(self) -> None:
        """Arranca (o reintenta) la descarga del modelo en segundo plano. Idempotente."""
        ...

    def status(self) -> dict[str, Any]:
        """``configured``, ``result`` (lo que devolvió ``finish``, o ``None``) y ``model``:
        ``{state, received, total, error}`` con ``state`` en
        ``idle | downloading | done | failed``."""
        ...

    def request_start(self) -> None:
        """La página terminó: el servidor de primer arranque puede cerrarse."""
        ...
