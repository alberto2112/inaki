"""ReetiquetarVinculoUseCase — completa el primer vínculo de una puerta.

Al vincular ``(canal, id_externo)`` a un usuario, lo ya aprendido en esa conversación
pasa a la identidad ``("user", usuario)``:

1. por cada agente, su ``IIdentityRelabeler`` (historial, recuerdos, digest);
2. el contexto por entidad: ``users/{channel}/{id}.md`` → ``users/user/{user}.md``;
3. ``mark_relabeled`` en el almacén.

Todo es idempotente. ``history.db`` y ``memories`` son ficheros distintos sin
transacción común, así que si falla UN agente el vínculo conserva
``reetiquetado_en = NULL`` y ``retry_pending()`` (al arrancar) lo repite.
Los demás agentes y el movimiento del contexto no esperan al roto.

Un vínculo ya marcado no se reintenta. Una consolidación en vuelo no deja recuerdos
varados en el scope viejo: relee la identidad de la conversación justo antes de
persistir (``ConsolidateMemoryUseCase``). Queda solo la ventana entre esa relectura y
el guardado; ``execute(vinculo)`` es idempotente si hiciera falta repetirlo.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from inaki.identity.domain.user import Link
from inaki.identity.ports import IIdentityStore
from inaki.identity.rate_limit import Clock
from inaki.kernel.ports.identity_port import IIdentityRelabeler
from inaki.shared.identity import USER_CHANNEL, IdentityScope

logger = logging.getLogger(__name__)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _safe_component(value: str) -> bool:
    """``True`` si ``valor`` sirve como UN componente de ruta (sin separadores ni ``..``)."""
    return (
        bool(value)
        and value not in (".", "..")
        and "/" not in value
        and "\\" not in value
        and "\x00" not in value
        and os.sep not in value
    )


class RelabelLinkUseCase:
    def __init__(
        self,
        *,
        relabelers: dict[str, IIdentityRelabeler],
        users_dir: str | Path,
        store: IIdentityStore,
        clock: Clock = _now_utc,
    ) -> None:
        self._relabelers = relabelers
        self._users_dir = Path(users_dir)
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
        if not self._move_context(source, target):
            full = False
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

    def _move_context(self, source: IdentityScope, target: IdentityScope) -> bool:
        """Mueve ``users/{channel}/{id}.md`` al del usuario.

        ``False`` solo si un error de E/S merece reintento. Un destino ya existente es un
        conflicto que reintentar no arregla: se loguea un ERROR y no se pisa.
        """
        for component in (source.channel, source.chat_id, target.chat_id):
            if not _safe_component(component):
                logger.error(
                    "Ruta de contexto por entidad inválida (componente %r): "
                    "no se mueve users/%s/%s.md.",
                    component,
                    source.channel,
                    source.chat_id,
                )
                return True  # reintentar no la arregla
        from_value = self._users_dir / source.channel / f"{source.chat_id}.md"
        to_value = self._users_dir / target.channel / f"{target.chat_id}.md"
        if not from_value.is_file():
            return True  # nada que mover (o ya movido)
        if os.path.lexists(to_value):
            logger.error(
                "No se mueve el contexto por entidad: el destino %s ya existe. "
                "Se conserva el origen %s; fusionalos a mano.",
                to_value,
                from_value,
            )
            return True
        try:
            to_value.parent.mkdir(parents=True, exist_ok=True)
            from_value.rename(to_value)
        except OSError:
            logger.exception("No se pudo mover %s a %s; se reintentará.", from_value, to_value)
            return False
        return True
