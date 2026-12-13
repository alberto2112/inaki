"""ReetiquetarVinculoUseCase — completa el primer vínculo de una puerta.

Al vincular ``(canal, id_externo)`` a un usuario, lo ya aprendido en esa conversación
pasa a la identidad ``("user", usuario)``:

1. por cada agente, su ``IIdentityRelabeler`` (historial, recuerdos, digest);
2. ``mark_relabeled`` en el almacén.

La memoria caliente no se mueve: un chat privado no vinculado no tiene turno, así
que el agente nunca escribió un ``hot.md`` para esa puerta (``user-data-layout``).

Todo es idempotente. ``history.db`` y ``memories`` son ficheros distintos sin
transacción común, así que si falla UN agente el vínculo conserva
``reetiquetado_en = NULL`` y ``retry_pending()`` (al arrancar) lo repite.
Los demás agentes no esperan al roto.

Un vínculo ya marcado no se reintenta. Una consolidación en vuelo no deja recuerdos
varados en el scope viejo: relee la identidad de la conversación justo antes de
persistir (``ConsolidateMemoryUseCase``). Queda solo la ventana entre esa relectura y
el guardado; ``execute(vinculo)`` es idempotente si hiciera falta repetirlo.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from inaki.identity.domain.user import Link
from inaki.identity.ports import IIdentityStore
from inaki.identity.rate_limit import Clock
from inaki.kernel.ports.identity_port import IIdentityRelabeler
from inaki.shared.identity import USER_CHANNEL, IdentityScope

logger = logging.getLogger(__name__)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


class RelabelLinkUseCase:
    def __init__(
        self,
        *,
        relabelers: dict[str, IIdentityRelabeler],
        store: IIdentityStore,
        clock: Clock = _now_utc,
    ) -> None:
        self._relabelers = relabelers
        self._store = store
        self._clock = clock

    async def execute(self, link: Link) -> bool:
        """Reetiqueta el vínculo. ``True`` si quedó completo y marcado en el almacén."""
        source = IdentityScope(link.channel, link.external_id)
        target = IdentityScope(USER_CHANNEL, link.user_id)
        full = True
        for agent_id, relabeler in self._relabelers.items():
            try:
                await relabeler.relabel(agent_id, source, target)
            except Exception:
                full = False
                logger.exception(
                    "Falló el reetiquetado del agente '%s' para %s:%s → %s:%s.",
                    agent_id,
                    source.channel,
                    source.chat_id,
                    target.channel,
                    target.chat_id,
                )
        if full:
            await self._store.mark_relabeled(link.channel, link.external_id, self._clock())
        return full

    async def retry_pending(self) -> int:
        """Repite el reetiquetado de los vínculos sin marcar. Devuelve cuántos completó."""
        completed = 0
        for link in await self._store.list_pending_relabel():
            if await self.execute(link):
                completed += 1
        return completed
