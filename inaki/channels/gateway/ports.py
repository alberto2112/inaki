"""Lo que el canal necesita del exterior, como interfaces estructurales.

El canal NO importa el composition root ni ``inaki.identity``: declara acá la forma
mínima de lo que consume y el ``AgentRuntime`` real la satisface por duck-typing.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.domain.identity import UserRole
from inaki.kernel.ports.llm_port import ILLMProvider
from inaki.kernel.ports.scope_registry_port import IScopeRegistry
from inaki.kernel.ports.tool_port import IToolExecutor
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.shared.identity import IdentityScope
from inaki.scheduler.ports.use_case import IManualTaskRunner
from inaki.scheduler.use_cases.schedule_task import ScheduleTaskUseCase
from inaki.shared.message import Message, Role


class WorkspaceConfigView(Protocol):
    """El ``workspace`` del agente: dónde guarda el canal los adjuntos (``<path>/gateway/``)."""

    @property
    def path(self) -> str: ...


class AgentConfigView(Protocol):
    """Subset de ``AgentConfig`` que el canal expone a la app."""

    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def description(self) -> str: ...

    @property
    def workspace(self) -> WorkspaceConfigView: ...


class Transcriber(Protocol):
    """``TranscribeAudioUseCase``: lo que el canal usa de la transcripción de voz."""

    def check_size(self, size_bytes: int) -> None: ...

    async def execute(
        self, audio: bytes, mime_type: str, *, declared_size: int | None = None
    ) -> str: ...


class PhotoResult(Protocol):
    """Lo que el canal lee de ``ProcessPhotoResult``."""

    @property
    def text_context(self) -> str: ...

    @property
    def should_skip_run_agent(self) -> bool: ...


class PhotoProcessor(Protocol):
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
    ) -> PhotoResult: ...


class Consolidator(Protocol):
    """``ConsolidateMemoryUseCase``: lo que el canal usa para "aprender y borrar" una sesión."""

    async def pending(self, conversation: IdentityScope) -> int: ...

    async def execute(self, conversation: IdentityScope | None = None) -> str: ...


class ReachableAgent(Protocol):
    """Lo que el canal lee de un ``AgentRuntime`` con ``channels.gateway`` activo."""

    @property
    def agent_config(self) -> AgentConfigView: ...

    @property
    def history_store(self) -> PaginableHistory: ...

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
    def consolidate_memory(self) -> Consolidator | None: ...

    """``None`` si el agente no consolida memoria: no hay nada que aprender al borrar."""

    @property
    def transcribe_audio(self) -> Transcriber | None: ...

    """``None`` si el agente no transcribe (``transcription`` ausente o con ``enabled: false``)."""

    @property
    def process_photo(self) -> PhotoProcessor | None: ...

    """``None`` si el agente no analiza fotos."""

    @property
    def tools(self) -> IToolExecutor | None: ...

    """Las tools del agente: ``/model``, ``/effort`` y ``/temperature`` usan ``config``."""

    @property
    def schedule_task(self) -> ScheduleTaskUseCase | None: ...

    """``None`` si el scheduler no está inicializado: ``/scheduler`` lo dice."""

    @property
    def manual_task_runner(self) -> IManualTaskRunner | None: ...

    """``None`` si no hay disparo manual: ``/scheduler run`` lo dice."""


class InstructionsStore(Protocol):
    """Las instrucciones de cada conversación, en el historial del agente."""

    async def load_instructions(self, agent_id: str, conversation: IdentityScope) -> str: ...

    async def save_instructions(
        self,
        agent_id: str,
        conversation: IdentityScope,
        text: str,
        *,
        only_if_absent: bool = False,
    ) -> None: ...


class PaginableHistory(InstructionsStore, Protocol):
    """Lectura paginada del historial de una conversación (``IHistoryStore.load_page``)."""

    async def load_page(
        self,
        agent_id: str,
        channel: str,
        chat_id: str,
        before_id: int | None,
        limit: int,
    ) -> list[tuple[int, Message]]: ...

    async def load_page_after(
        self,
        agent_id: str,
        channel: str,
        chat_id: str,
        after_id: int,
        limit: int,
    ) -> list[tuple[int, Message]]: ...

    async def is_user_message(
        self, agent_id: str, channel: str, chat_id: str, message_id: int
    ) -> bool: ...

    async def find_client_message(
        self, agent_id: str, channel: str, chat_id: str, client_message_id: str
    ) -> int | None: ...

    async def message_roles(
        self, agent_id: str, channel: str, chat_id: str, message_ids: Sequence[int]
    ) -> dict[int, tuple[Role, str | None]]: ...

    async def delete_from(self, agent_id: str, channel: str, chat_id: str, from_id: int) -> int: ...

    async def withdraw_queued(
        self, agent_id: str, channel: str, chat_id: str, client_message_ids: Sequence[str]
    ) -> list[tuple[int, str]] | None: ...

    async def enrich_queued(self, agent_id: str, message_id: int, content: str) -> bool: ...

    async def last_queued_id(self, agent_id: str, channel: str = "", chat_id: str = "") -> int: ...


class DirectoryUser(Protocol):
    """Lo que las tools de dispositivo leen de un usuario (``User`` de ``identity``)."""

    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def role(self) -> UserRole: ...

    @property
    def revoked_at(self) -> datetime | None: ...


class UserDirectory(Protocol):
    """Los usuarios del servidor: con él una tool de dispositivo resuelve ``owner`` y el
    rol de quien la pide. El ``IIdentityStore`` real lo satisface por duck-typing."""

    async def list_users(self) -> Sequence[DirectoryUser]: ...
