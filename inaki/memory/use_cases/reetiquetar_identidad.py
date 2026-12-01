"""ReetiquetarIdentidadUseCase — mueve lo ya aprendido de una conversación a la identidad del usuario.

Implementa ``IReetiquetadorDeIdentidad`` para UN agente. Al vincular una conversación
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


class ReetiquetarIdentidadUseCase:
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

    async def reetiquetar(
        self, agent_id: str, origen: IdentityScope, destino: IdentityScope
    ) -> int:
        """Devuelve la cantidad de recuerdos movidos (0 si ya estaba hecho)."""
        await self._history.save_identity(agent_id, origen, destino)
        movidos = await self._memory.relabel_scope(agent_id, origen, destino)
        await self._digest.write(destino.channel, destino.chat_id)
        self._borrar_digest_viejo(agent_id, origen, destino)
        return movidos

    def _borrar_digest_viejo(
        self, agent_id: str, origen: IdentityScope, destino: IdentityScope
    ) -> None:
        viejo = self._settings.resolved_digest_path(agent_id, origen.channel, origen.chat_id)
        nuevo = self._settings.resolved_digest_path(agent_id, destino.channel, destino.chat_id)
        if viejo == nuevo:
            return
        try:
            viejo.unlink(missing_ok=True)
        except OSError as exc:
            # Un digest viejo que no se borra no rompe nada (nadie lo lee ya): se avisa.
            logger.warning("No se pudo borrar el digest viejo %s: %s", viejo, exc)
