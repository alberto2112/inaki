"""ReetiquetarVinculoUseCase — completa el primer vínculo de una puerta.

Al vincular ``(canal, id_externo)`` a un usuario, lo ya aprendido en esa conversación
pasa a la identidad ``("user", usuario)``:

1. por cada agente, su ``IReetiquetadorDeIdentidad`` (historial, recuerdos, digest);
2. el contexto por entidad: ``users/{canal}/{id}.md`` → ``users/user/{usuario}.md``;
3. ``marcar_reetiquetado`` en el almacén.

Todo es idempotente. ``history.db`` y ``memories`` son ficheros distintos sin
transacción común, así que si falla UN agente el vínculo conserva
``reetiquetado_en = NULL`` y ``reintentar_pendientes()`` (al arrancar) lo repite.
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

from inaki.identity.domain.usuario import Vinculo
from inaki.identity.ports import IIdentityStore
from inaki.identity.rate_limit import Reloj
from inaki.kernel.ports.identity_port import IReetiquetadorDeIdentidad
from inaki.shared.identity import CANAL_USUARIO, IdentityScope

logger = logging.getLogger(__name__)


def _ahora_utc() -> datetime:
    return datetime.now(timezone.utc)


def _componente_seguro(valor: str) -> bool:
    """``True`` si ``valor`` sirve como UN componente de ruta (sin separadores ni ``..``)."""
    return (
        bool(valor)
        and valor not in (".", "..")
        and "/" not in valor
        and "\\" not in valor
        and "\x00" not in valor
        and os.sep not in valor
    )


class ReetiquetarVinculoUseCase:
    def __init__(
        self,
        *,
        reetiquetadores: dict[str, IReetiquetadorDeIdentidad],
        users_dir: str | Path,
        store: IIdentityStore,
        reloj: Reloj = _ahora_utc,
    ) -> None:
        self._reetiquetadores = reetiquetadores
        self._users_dir = Path(users_dir)
        self._store = store
        self._reloj = reloj

    async def execute(self, vinculo: Vinculo) -> bool:
        """Reetiqueta el vínculo. ``True`` si quedó completo y marcado en el almacén."""
        origen = IdentityScope(vinculo.canal, vinculo.id_externo)
        destino = IdentityScope(CANAL_USUARIO, vinculo.usuario_id)
        completo = True
        for agent_id, reetiquetador in self._reetiquetadores.items():
            try:
                await reetiquetador.reetiquetar(agent_id, origen, destino)
            except Exception:
                completo = False
                logger.exception(
                    "Falló el reetiquetado del agente '%s' para %s:%s → %s:%s.",
                    agent_id,
                    origen.channel,
                    origen.chat_id,
                    destino.channel,
                    destino.chat_id,
                )
        if not self._mover_contexto(origen, destino):
            completo = False
        if completo:
            await self._store.marcar_reetiquetado(vinculo.canal, vinculo.id_externo, self._reloj())
        return completo

    async def reintentar_pendientes(self) -> int:
        """Repite el reetiquetado de los vínculos sin marcar. Devuelve cuántos completó."""
        completados = 0
        for vinculo in await self._store.listar_pendientes_reetiquetado():
            if await self.execute(vinculo):
                completados += 1
        return completados

    def _mover_contexto(self, origen: IdentityScope, destino: IdentityScope) -> bool:
        """Mueve ``users/{canal}/{id}.md`` al del usuario.

        ``False`` solo si un error de E/S merece reintento. Un destino ya existente es un
        conflicto que reintentar no arregla: se loguea un ERROR y no se pisa.
        """
        for componente in (origen.channel, origen.chat_id, destino.chat_id):
            if not _componente_seguro(componente):
                logger.error(
                    "Ruta de contexto por entidad inválida (componente %r): "
                    "no se mueve users/%s/%s.md.",
                    componente,
                    origen.channel,
                    origen.chat_id,
                )
                return True  # reintentar no la arregla
        desde = self._users_dir / origen.channel / f"{origen.chat_id}.md"
        hacia = self._users_dir / destino.channel / f"{destino.chat_id}.md"
        if not desde.is_file():
            return True  # nada que mover (o ya movido)
        if os.path.lexists(hacia):
            logger.error(
                "No se mueve el contexto por entidad: el destino %s ya existe. "
                "Se conserva el origen %s; fusionalos a mano.",
                hacia,
                desde,
            )
            return True
        try:
            hacia.parent.mkdir(parents=True, exist_ok=True)
            desde.rename(hacia)
        except OSError:
            logger.exception("No se pudo mover %s a %s; se reintentará.", desde, hacia)
            return False
        return True
