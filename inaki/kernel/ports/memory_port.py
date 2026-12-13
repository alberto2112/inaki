from typing import Protocol, runtime_checkable

from inaki.kernel.domain.memory import MemoryEntry
from inaki.shared.identity import IdentityScope


@runtime_checkable
class IMemoryRepository(Protocol):
    """Port estructural para repositorios de memoria.

    Declarado como Protocol (no ABC) para permitir duck typing — útil en
    tests con fakes que implementan los métodos sin heredar explícitamente.
    Misma convención que IEmbeddingProvider.
    """

    async def store(self, entry: MemoryEntry) -> None: ...

    async def search_with_scores(
        self,
        query_vec: list[float],
        top_k: int = 5,
        *,
        agent_id: str | None = None,
        channel: str | None = None,
        chat_id: str | None = None,
    ) -> list[tuple[MemoryEntry, float]]:
        """
        Busca las memorias más similares y devuelve pares (entrada, score coseno).

        El score se calcula como ``score = 1 - distance² / 2`` donde ``distance``
        es la distancia L2 entre vectores normalizados. Para vectores unitarios
        esto equivale exactamente al coseno ∈ [-1, 1].

        Args:
            query_vec: Vector de embedding de la consulta (dimensión 384).
            top_k: Número máximo de resultados.
            agent_id, channel, chat_id: Filtros con la semántica de
                ``get_recent`` (``None`` = sin filtro por ese campo). Se aplican
                ANTES del corte de ``top_k``.

        Returns:
            Lista de tuplas (MemoryEntry, score) ordenada por score descendente.
        """
        ...

    async def get_recent(
        self,
        limit: int = 10,
        agent_id: str | None = None,
        channel: str | None = None,
        chat_id: str | None = None,
    ) -> list[MemoryEntry]:
        """
        Devuelve los `limit` recuerdos más recientes, opcionalmente filtrados por
        ``(agent_id, channel, chat_id)``. Cada filtro es opcional e
        independiente; ``None`` significa "sin filtro por ese campo".

        Las memorias soft-deleted (``deleted=True``) no se incluyen.
        """
        ...

    async def get_by_id(self, memory_id: str) -> MemoryEntry | None:
        """
        Devuelve la entry por id ignorando el flag ``deleted``, o ``None`` si
        el id no existe en absoluto. Útil para diagnosticar delete fallido:
        distingue "ya borrada" (returns entry con deleted=True) de "nunca
        existió" (returns None).
        """
        ...

    async def delete(self, memory_id: str) -> MemoryEntry | None:
        """
        Soft-delete por id. La entry deja de aparecer en ``search`` y
        ``get_recent`` pero permanece en almacenamiento (reversible).

        Devuelve la entry borrada (con ``deleted=True``) o ``None`` si el id
        no existía o ya estaba borrado (idempotencia).
        """
        ...

    async def update(
        self,
        memory_id: str,
        content: str | None = None,
        tags: list[str] | None = None,
        relevance: float | None = None,
        embedding: list[float] | None = None,
    ) -> MemoryEntry | None:
        """
        Update parcial. Solo se actualizan los campos no-``None``.

        Si se cambia ``content``, el caller debería pasar también ``embedding``
        recomputado — el repo NO recalcula embeddings automáticamente porque
        no tiene la dependencia del ``IEmbeddingProvider``.

        Devuelve la entry actualizada o ``None`` si el id no existe o está
        soft-deleted (no se permite editar un recuerdo borrado).
        """
        ...

    async def load_unreconciled(
        self,
        agent_id: str,
        channel: str | None = None,
        chat_id: str | None = None,
    ) -> list[MemoryEntry]:
        """Devuelve recuerdos activos (deleted=0) que aún no fueron reconciliados (reconciled=0).

        Filtra siempre por ``agent_id``. Si ``channel`` o ``chat_id`` son distintos de
        ``None``, aplica también ese filtro (match exacto). ``None`` significa "sin filtro
        por ese campo" — devuelve recuerdos de todos los scopes del agente.

        Resultados ordenados por created_at ASC (los más viejos primero) para que el
        protocolo de reconciliación los procese en orden cronológico.
        """
        ...

    async def mark_reconciled(self, ids: list[str]) -> int:
        """Marca como reconciliados los recuerdos con los ids dados.

        Actualiza ``reconciled=1`` para cada id de la lista que exista y NO esté
        ya marcado. Si ``ids`` está vacío, es un no-op que devuelve 0 sin tocar
        la base de datos.

        Devuelve el número de filas efectivamente actualizadas (puede ser menor
        que ``len(ids)`` si algún id no existe o ya estaba reconciliado).

        IMPORTANTE: opera SOLO sobre la lista de ids recibida — NUNCA actualiza
        en lote global por agent_id. Esto preserva granularidad y evita el bug
        histórico de ``mark_infused`` que marcaba global.
        """
        ...

    async def list_scopes(self, agent_id: str) -> list[tuple[str, str]]:
        """Devuelve los ``(channel, chat_id)`` distintos donde ``agent_id`` tiene recuerdos.

        Mismos filtros que ``get_recent``: excluye los soft-deleted, y solo el
        agente pedido (el fichero de memoria es compartido). Los recuerdos sin
        ``channel`` o sin ``chat_id`` no definen un scope de digest y se omiten.
        """
        ...

    async def relabel_scope(
        self,
        agent_id: str,
        source: IdentityScope,
        target: IdentityScope,
    ) -> int:
        """Reetiqueta los recuerdos del scope ``origen`` al scope ``destino``.

        Filtra SIEMPRE por ``agent_id`` (el fichero de memoria es compartido
        entre agentes) y por match exacto de ``(channel, chat_id)``: un grupo
        tiene otro ``chat_id`` y no se toca. Incluye los soft-deleted, para que
        no queden filas huérfanas en el scope viejo. Idempotente: una segunda
        llamada no encuentra nada que mover.

        Devuelve el número de filas movidas.
        """
        ...
