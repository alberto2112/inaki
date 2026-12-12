"""ReetiquetarIdentidadUseCase — mueve lo ya aprendido de una conversación a la identidad del usuario.

Implementa ``IIdentityRelabeler`` para UN agente. Al vincular una conversación
``(canal, id_externo)`` a una identidad ``("user", slug)``:

1. fija la identidad de la conversación origen en ``history.db`` (el turno siguiente
   lee el digest de la identidad);
2. reetiqueta los recuerdos del agente de ``origen`` a ``destino``;
3. regenera el digest de ``destino`` (el mismo ``DigestWriter`` de la consolidación);
4. borra el digest viejo, salvo que la plantilla resuelva a la misma ruta.

Cada paso es idempotente: ``history.db`` y ``memories`` son ficheros distintos sin
transacción común, así que el llamador reintenta hasta completar.
"""

from __future__ import annotations

import logging

from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.memory.use_cases.digest import DigestWriter
from inaki.shared.identity import IdentityScope

logger = logging.getLogger(__name__)


class RelabelIdentityUseCase:
    def __init__(
        self,
        *,
        history: IHistoryStore,
        memory: IMemoryRepository,
        digest: DigestWriter,
        settings: MemorySettings,
    ) -> None:
        self._history = history
        self._memory = memory
        self._digest = digest
        self._settings = settings

    async def relabel(self, agent_id: str, source: IdentityScope, target: IdentityScope) -> int:
        """Devuelve la cantidad de recuerdos movidos (0 si ya estaba hecho)."""
        await self._history.save_identity(agent_id, source, target)
        moved = await self._memory.relabel_scope(agent_id, source, target)
        await self._digest.write(target.channel, target.chat_id)
        self._delete_old_digest(agent_id, source, target)
        return moved

    def _delete_old_digest(
        self, agent_id: str, source: IdentityScope, target: IdentityScope
    ) -> None:
        old = self._settings.resolved_digest_path(agent_id, source.channel, source.chat_id)
        new_value = self._settings.resolved_digest_path(agent_id, target.channel, target.chat_id)
        if old == new_value:
            return
        try:
            old.unlink(missing_ok=True)
        except OSError as exc:
            # Un digest viejo que no se borra no rompe nada (nadie lo lee ya): se avisa.
            logger.warning("No se pudo borrar el digest viejo %s: %s", old, exc)
