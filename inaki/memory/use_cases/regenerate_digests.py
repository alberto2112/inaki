"""RegenerarDigestsFaltantes — recrea, por agente, los digests que aún no existen.

El digest vive en la carpeta de entidad del agente (``people/<slug>/digest.md`` o
``groups/<canal>/<chat>/digest.md``). Los ficheros de layouts anteriores no se mueven:
al arrancar se regenera, para cada scope donde el agente tiene recuerdos, el digest de
la ruta actual si falta. El contenido ya sale filtrado por ``agent_id``.
"""

from __future__ import annotations

import logging

from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.memory.use_cases.digest import DigestWriter
from inaki.shared.identity import IdentityScope

logger = logging.getLogger(__name__)


class RegenerateMissingDigests:
    """Best-effort: un fallo se loguea como ERROR y nunca aborta el arranque."""

    def __init__(
        self,
        *,
        memory: IMemoryRepository,
        digest: DigestWriter,
        settings: MemorySettings,
        agent_id: str,
    ) -> None:
        self._memory = memory
        self._digest = digest
        self._settings = settings
        self._agent_id = agent_id

    async def execute(self) -> int:
        """Devuelve cuántos digests se regeneraron (los que ya existían no se tocan)."""
        try:
            scopes = await self._memory.list_scopes(self._agent_id)
            regenerated = 0
            for channel, chat_id in scopes:
                path = self._settings.digest_file(IdentityScope(channel or "", chat_id or ""))
                if path is None or path.exists():
                    continue
                await self._digest.write(channel, chat_id)
                regenerated += 1
        except Exception:
            logger.exception(
                "Agente '%s': no se pudieron regenerar los digests faltantes. Sus digests "
                "por scope no se rehacen en el arranque (el turno corre sin digest hasta "
                "la próxima consolidación o escritura de la tool `memory`).",
                self._agent_id,
            )
            return 0
        if regenerated:
            logger.info(
                "Agente '%s': %d digest(s) regenerado(s) en su carpeta de entidad",
                self._agent_id,
                regenerated,
            )
        return regenerated
