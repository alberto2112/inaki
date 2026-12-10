"""Lo que el canal necesita del exterior, como interfaces estructurales.

El canal NO importa el composition root ni ``inaki.identity``: declara acá la forma
mínima de lo que consume y el ``AgentRuntime`` real la satisface por duck-typing.
"""

from __future__ import annotations

from typing import Protocol

from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.ports.llm_port import ILLMProvider
from inaki.kernel.ports.scope_registry_port import IScopeRegistry
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message


class ConfigDeWorkspace(Protocol):
    """El ``workspace`` del agente: dónde guarda el canal los adjuntos (``<path>/android/``)."""

    @property
    def path(self) -> str: ...


class ConfigDeAgente(Protocol):
    """Subset de ``AgentConfig`` que el canal expone a la app."""

    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def description(self) -> str: ...

    @property
    def workspace(self) -> ConfigDeWorkspace: ...


class Transcriptor(Protocol):
    """``TranscribeAudioUseCase``: lo que el canal usa de la transcripción de voz."""

    def check_size(self, size_bytes: int) -> None: ...

    async def execute(
        self, audio: bytes, mime_type: str, *, declared_size: int | None = None
    ) -> str: ...


class ResultadoDeFoto(Protocol):
    """Lo que el canal lee de ``ProcessPhotoResult``."""

    @property
    def text_context(self) -> str: ...

    @property
    def should_skip_run_agent(self) -> bool: ...


class ProcesadorDeFotos(Protocol):
    """``ProcessPhotoUseCase``: reconocimiento facial y descripción de escena."""

    async def execute(
        self,
        image_bytes: bytes,
        history_id: int,
        agent_id: str,
        channel: str,
        chat_id: str,
        chat_type: str,
        analysis_only: bool = False,
        scene_prompt: str | None = None,
    ) -> ResultadoDeFoto: ...


class Consolidador(Protocol):
    """``ConsolidateMemoryUseCase``: lo que el canal usa para "aprender y borrar" una sesión."""

    async def pendientes(self, conversacion: IdentityScope) -> int: ...

    async def execute(self, conversacion: IdentityScope | None = None) -> str: ...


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

    @property
    def llm(self) -> ILLMProvider: ...

    """El LLM del agente: de ahí sale el título automático de una conversación."""

    @property
    def consolidate_memory(self) -> Consolidador | None: ...

    """``None`` si el agente no consolida memoria: no hay nada que aprender al borrar."""

    @property
    def transcribe_audio(self) -> Transcriptor | None: ...

    """``None`` si el agente no transcribe (``transcription`` ausente o con ``enabled: false``)."""

    @property
    def process_photo(self) -> ProcesadorDeFotos | None: ...

    """``None`` si el agente no analiza fotos."""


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
