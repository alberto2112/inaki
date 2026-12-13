"""Tests unitarios para ReconcileMemoryUseCase — protocolo de reconciliación."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

from inaki.kernel.domain.memory import MemoryEntry
from inaki.kernel.domain.agent_settings import MemorySettings, ReconciliationSettings
from inaki.memory.use_cases.reconcile_memory import _RECONCILER_PROMPT, ReconcileMemoryUseCase

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _entry(
    eid: str,
    content: str,
    *,
    channel: str | None = "telegram",
    chat_id: str | None = "100",
    relevance: float = 0.9,
    reconciled: bool = False,
) -> MemoryEntry:
    """Crea un MemoryEntry mínimo para tests."""
    return MemoryEntry(
        id=eid,
        content=content,
        embedding=[0.1] * 384,
        relevance=relevance,
        tags=[],
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        agent_id="test",
        channel=channel,
        chat_id=chat_id,
        reconciled=reconciled,
    )


def _make_uc(mock_llm, mock_memory, mock_embedder) -> ReconcileMemoryUseCase:
    cfg = MemorySettings(
        reconciliation=ReconciliationSettings(similarity_threshold=0.80, top_k=10),
    )
    return ReconcileMemoryUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        agent_id="test",
        memory_config=cfg,
    )


# ---------------------------------------------------------------------------
# 1. Sin seeds — no-op
# ---------------------------------------------------------------------------


async def test_without_seeds_returns_message_without_operating(
    mock_llm, mock_memory, mock_embedder
):
    mock_memory.load_unreconciled.return_value = []
    uc = _make_uc(mock_llm, mock_memory, mock_embedder)

    result = await uc.execute()

    assert "no hay recuerdos nuevos" in result.lower()
    mock_memory.mark_reconciled.assert_not_called()
    mock_llm.complete.assert_not_called()


# ---------------------------------------------------------------------------
# 2. Seed sin vecinos sobre el umbral → mark_reconciled([seed.id]), sin LLM
# ---------------------------------------------------------------------------


async def test_seed_without_neighbors_marks_reconciled_without_calling_llm(
    mock_llm, mock_memory, mock_embedder
):
    seed = _entry("seed-1", "me gusta el café")
    mock_memory.load_unreconciled.return_value = [seed]
    # search_with_scores devuelve el propio seed con score alto, pero sin vecinos distintos
    mock_memory.search_with_scores.return_value = [(seed, 0.99)]

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    mock_memory.mark_reconciled.assert_called_once_with(["seed-1"])
    mock_llm.complete.assert_not_called()


async def test_seed_without_neighbors_above_threshold_marks_reconciled(
    mock_llm, mock_memory, mock_embedder
):
    seed = _entry("seed-1", "me gusta el café")
    neighbor = _entry("vecino-1", "algo no relacionado")
    mock_memory.load_unreconciled.return_value = [seed]
    # score < 0.80 → no entra al cluster
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.5)]

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    mock_memory.mark_reconciled.assert_called_once_with(["seed-1"])
    mock_llm.complete.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Acción merge
# ---------------------------------------------------------------------------


async def test_merge_creates_new_entry_with_reconciled_true(mock_llm, mock_memory, mock_embedder):
    seed = _entry("seed-1", "estoy enfermo con gripe")
    neighbor = _entry("vecino-1", "ya me recuperé de la gripe")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.92)]
    mock_memory.delete.return_value = neighbor  # simula borrado exitoso

    action = {
        "action": "merge",
        "target_ids": ["vecino-1"],
        "new_content": "Tuvo gripe en enero; recuperado en febrero, ya sin tratamiento",
        "new_relevance": 0.9,
        "new_tags": ["salud"],
    }
    from inaki.kernel.domain.llm_response import LLMResponse

    mock_llm.complete.return_value = LLMResponse.of_text(json.dumps([action]))
    mock_embedder.embed_passage.return_value = [0.2] * 384

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    # Debe haber llamado embed_passage con el nuevo contenido
    mock_embedder.embed_passage.assert_called_once_with(
        "Tuvo gripe en enero; recuperado en febrero, ya sin tratamiento"
    )

    # El nuevo MemoryEntry se persiste con reconciled=True (anti-loop)
    mock_memory.store.assert_called_once()
    new_value = mock_memory.store.call_args.args[0]
    assert new_value.reconciled is True
    assert new_value.content == "Tuvo gripe en enero; recuperado en febrero, ya sin tratamiento"
    assert new_value.relevance == 0.9
    assert new_value.tags == ["salud"]
    assert new_value.agent_id == "test"
    assert new_value.channel == "telegram"
    assert new_value.chat_id == "100"

    # Los target_ids se soft-deletean
    mock_memory.delete.assert_called_once_with("vecino-1")


async def test_merge_includes_target_in_deleted_ids_not_reconciled(
    mock_llm, mock_memory, mock_embedder
):
    """El id borrado por merge no debe aparecer en mark_reconciled."""
    seed = _entry("seed-1", "estoy enfermo")
    neighbor = _entry("vecino-1", "me recuperé")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.90)]
    mock_memory.delete.return_value = neighbor

    action = {
        "action": "merge",
        "target_ids": ["vecino-1"],
        "new_content": "Tuvo gripe y se recuperó",
        "new_relevance": 0.85,
        "new_tags": [],
    }
    from inaki.kernel.domain.llm_response import LLMResponse

    mock_llm.complete.return_value = LLMResponse.of_text(json.dumps([action]))
    mock_embedder.embed_passage.return_value = [0.2] * 384

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    # mark_reconciled debe incluir seed-1 (no borrado) pero NO vecino-1 (borrado)
    calls = mock_memory.mark_reconciled.call_args_list
    reconciled_ids = [arg for call in calls for arg in call.args[0]]
    assert "seed-1" in reconciled_ids
    assert "vecino-1" not in reconciled_ids


# ---------------------------------------------------------------------------
# 4. Acción supersede
# ---------------------------------------------------------------------------


async def test_supersedes_deletes_target_ids(mock_llm, mock_memory, mock_embedder):
    seed = _entry("seed-1", "tomo ibuprofeno")
    neighbor = _entry("vecino-1", "ya no tomo ibuprofeno")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.88)]
    mock_memory.delete.return_value = neighbor

    action = {"action": "supersede", "target_ids": ["vecino-1"]}
    from inaki.kernel.domain.llm_response import LLMResponse

    mock_llm.complete.return_value = LLMResponse.of_text(json.dumps([action]))

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    mock_memory.delete.assert_called_once_with("vecino-1")
    mock_memory.store.assert_not_called()


# ---------------------------------------------------------------------------
# 5. Acción downweight
# ---------------------------------------------------------------------------


async def test_downweight_updates_relevance(mock_llm, mock_memory, mock_embedder):
    seed = _entry("seed-1", "algo nuevo importante")
    neighbor = _entry("vecino-1", "algo viejo quizás obsoleto", relevance=0.8)
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.85)]
    mock_memory.update.return_value = neighbor

    action = {"action": "downweight", "target_ids": ["vecino-1"], "new_relevance": 0.2}
    from inaki.kernel.domain.llm_response import LLMResponse

    mock_llm.complete.return_value = LLMResponse.of_text(json.dumps([action]))

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    mock_memory.update.assert_called_once_with("vecino-1", relevance=0.2)
    mock_memory.delete.assert_not_called()
    mock_memory.store.assert_not_called()


# ---------------------------------------------------------------------------
# 6. Acción keep → no borra ni crea, pero marca reconciliado
# ---------------------------------------------------------------------------


async def test_keep_does_not_modify_entries_but_marks_reconciled(
    mock_llm, mock_memory, mock_embedder
):
    seed = _entry("seed-1", "prefiero café")
    neighbor = _entry("vecino-1", "siempre toma café")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.91)]

    from inaki.kernel.domain.llm_response import LLMResponse

    mock_llm.complete.return_value = LLMResponse.of_text(json.dumps([{"action": "keep"}]))

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    mock_memory.delete.assert_not_called()
    mock_memory.store.assert_not_called()
    mock_memory.update.assert_not_called()

    # Ambos ids deben quedar marcados como reconciliados
    calls = mock_memory.mark_reconciled.call_args_list
    reconciled_ids = [arg for call in calls for arg in call.args[0]]
    assert "seed-1" in reconciled_ids
    assert "vecino-1" in reconciled_ids


# ---------------------------------------------------------------------------
# 7. Filtrado por scope — vecino de otro scope no entra al cluster
# ---------------------------------------------------------------------------


async def test_neighbor_of_other_scope_does_not_enter_cluster(mock_llm, mock_memory, mock_embedder):
    seed = _entry("seed-1", "algo", channel="telegram", chat_id="100")
    neighbor_same = _entry("vec-ok", "similar", channel="telegram", chat_id="100")
    neighbor_other_channel = _entry("vec-canal", "similar", channel="cli", chat_id="100")
    neighbor_other_chat = _entry("vec-chat", "similar", channel="telegram", chat_id="999")
    neighbor_without_scope = _entry("vec-none", "similar", channel=None, chat_id=None)

    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [
        (seed, 0.99),
        (neighbor_same, 0.90),
        (neighbor_other_channel, 0.95),  # score alto pero scope distinto
        (neighbor_other_chat, 0.93),  # scope distinto
        (neighbor_without_scope, 0.91),  # scope distinto (None != "telegram")
    ]

    from inaki.kernel.domain.llm_response import LLMResponse

    # LLM solo debe recibir seed-1 y vec-ok
    mock_llm.complete.return_value = LLMResponse.of_text("[]")

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    # El LLM se llamó (hay vecino en el mismo scope)
    mock_llm.complete.assert_called_once()
    # Verificar que el task enviado al LLM solo contiene los ids del scope correcto
    call_args = mock_llm.complete.call_args
    messages = call_args.kwargs.get("messages") or call_args.args[0]
    task_content = messages[0].content
    assert "seed-1" in task_content
    assert "vec-ok" in task_content
    assert "vec-canal" not in task_content
    assert "vec-chat" not in task_content
    assert "vec-none" not in task_content


# ---------------------------------------------------------------------------
# 8. Vecino por debajo del umbral no entra al cluster
# ---------------------------------------------------------------------------


async def test_neighbor_below_threshold_does_not_enter_cluster(
    mock_llm, mock_memory, mock_embedder
):
    seed = _entry("seed-1", "algo")
    neighbor_below = _entry("vec-bajo", "similar", relevance=0.5)
    mock_memory.load_unreconciled.return_value = [seed]
    # score=0.79 < threshold=0.80 → excluido
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor_below, 0.79)]

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    # Sin vecinos → no llama al LLM
    mock_llm.complete.assert_not_called()
    mock_memory.mark_reconciled.assert_called_once_with(["seed-1"])


# ---------------------------------------------------------------------------
# 9. Anti-loop: el MemoryEntry creado por merge tiene reconciled=True
# ---------------------------------------------------------------------------


async def test_new_merge_entry_has_reconciled_true(mock_llm, mock_memory, mock_embedder):
    """Garantía explícita del anti-loop: el nuevo recuerdo no re-entra como seed."""
    seed = _entry("s1", "contenido A")
    neighbor = _entry("v1", "contenido B")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.90)]
    mock_memory.delete.return_value = neighbor

    action = {
        "action": "merge",
        "target_ids": ["v1"],
        "new_content": "contenido fusionado",
        "new_relevance": 0.85,
        "new_tags": [],
    }
    from inaki.kernel.domain.llm_response import LLMResponse

    mock_llm.complete.return_value = LLMResponse.of_text(json.dumps([action]))
    mock_embedder.embed_passage.return_value = [0.2] * 384

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    stored = mock_memory.store.call_args.args[0]
    assert stored.reconciled is True


# ---------------------------------------------------------------------------
# 10. JSON con texto alrededor → se parsea igual (vía extract_json_array)
# ---------------------------------------------------------------------------


async def test_llm_returns_json_with_preamble_is_parsed(mock_llm, mock_memory, mock_embedder):
    seed = _entry("s1", "algo")
    neighbor = _entry("v1", "similar")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.85)]
    mock_memory.delete.return_value = neighbor

    # El LLM agrega texto alrededor del JSON
    raw = (
        "Aquí está mi análisis del cluster:\n"
        '[{"action": "supersede", "target_ids": ["v1"]}]\n'
        "No hay nada más que decir."
    )
    from inaki.kernel.domain.llm_response import LLMResponse

    mock_llm.complete.return_value = LLMResponse.of_text(raw)

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    # Debe haber aplicado el supersede
    mock_memory.delete.assert_called_once_with("v1")


# ---------------------------------------------------------------------------
# 11. LLM devuelve basura no-JSON → cluster se saltea (best-effort)
# ---------------------------------------------------------------------------


async def test_llm_returns_garbage_skips_cluster_and_continues(
    mock_llm, mock_memory, mock_embedder
):
    seed1 = _entry("s1", "algo")
    neighbor1 = _entry("v1", "similar")
    seed2 = _entry("s2", "otro tema", channel="telegram", chat_id="200")
    # seed2 no tiene vecinos → se marca directamente
    mock_memory.load_unreconciled.return_value = [seed1, seed2]

    def fake_search(embedding, top_k, **_filters):
        # Para seed1: devuelve vecino1 también
        # Para seed2: devuelve solo seed2 (sin vecinos)
        if embedding == seed1.embedding:
            return [(seed1, 0.99), (neighbor1, 0.90)]
        return [(seed2, 0.99)]

    mock_memory.search_with_scores.side_effect = fake_search

    from inaki.kernel.domain.llm_response import LLMResponse

    mock_llm.complete.return_value = LLMResponse.of_text("esto no es json para nada!@#$")

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()  # no debe lanzar

    # seed1 se marca reconciliado (aunque el LLM falló, best-effort)
    # seed2 se marca reconciliado (sin vecinos, path directo)
    calls = mock_memory.mark_reconciled.call_args_list
    all_ids = [arg for call in calls for arg in call.args[0]]
    assert "s1" in all_ids
    assert "s2" in all_ids


# ---------------------------------------------------------------------------
# 12. set_reconciler → delega al one-shot en vez del LLM directo
# ---------------------------------------------------------------------------


async def test_set_reconciler_uses_one_shot_instead_of_llm(mock_llm, mock_memory, mock_embedder):
    seed = _entry("s1", "algo")
    neighbor = _entry("v1", "similar")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.90)]

    mock_one_shot = AsyncMock()
    mock_one_shot.execute.return_value = "[]"

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    uc.set_reconciler(mock_one_shot, max_iterations=3, timeout_seconds=60)

    await uc.execute()

    # El one-shot se invocó; el LLM directo NO
    mock_one_shot.execute.assert_called_once()
    mock_llm.complete.assert_not_called()

    # Verifica parámetros del one-shot
    call_kwargs = mock_one_shot.execute.call_args.kwargs
    # Sin override → el sub-agente hereda el _RECONCILER_PROMPT default
    assert call_kwargs.get("system_prompt") == _RECONCILER_PROMPT
    assert call_kwargs.get("max_iterations") == 3
    assert call_kwargs.get("timeout_seconds") == 60


async def test_set_reconciler_with_override_uses_subagent_prompt(
    mock_llm, mock_memory, mock_embedder
):
    """Si el sub-agente declara system_prompt propio, sobreescribe el default."""
    seed = _entry("s1", "algo")
    neighbor = _entry("v1", "similar")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.90)]

    mock_one_shot = AsyncMock()
    mock_one_shot.execute.return_value = "[]"

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    uc.set_reconciler(mock_one_shot, system_prompt_override="PROMPT CUSTOM DEL SUBAGENTE")

    await uc.execute()

    call_kwargs = mock_one_shot.execute.call_args.kwargs
    assert call_kwargs.get("system_prompt") == "PROMPT CUSTOM DEL SUBAGENTE"
    assert call_kwargs.get("system_prompt") != _RECONCILER_PROMPT


# ---------------------------------------------------------------------------
# 13. Anti-doble-proceso: id ya en procesados no se re-procesa
# ---------------------------------------------------------------------------


async def test_processed_id_is_not_reprocessed(mock_llm, mock_memory, mock_embedder):
    """Si un id aparece como seed Y como vecino de otro seed anterior, se saltea."""
    seed1 = _entry("s1", "algo A")
    seed2 = _entry("s2", "algo B")  # también es vecino de s1
    mock_memory.load_unreconciled.return_value = [seed1, seed2]

    def fake_search(embedding, top_k, **_filters):
        # s1 tiene a s2 como vecino (score alto)
        if embedding == seed1.embedding:
            return [(seed1, 0.99), (seed2, 0.92)]
        return [(seed2, 0.99)]

    mock_memory.search_with_scores.side_effect = fake_search
    mock_memory.delete.return_value = seed2

    action = {
        "action": "merge",
        "target_ids": ["s2"],
        "new_content": "fusionado",
        "new_relevance": 0.85,
        "new_tags": [],
    }
    from inaki.kernel.domain.llm_response import LLMResponse

    mock_llm.complete.return_value = LLMResponse.of_text(json.dumps([action]))
    mock_embedder.embed_passage.return_value = [0.2] * 384

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    # El LLM solo se llama UNA vez (para el cluster de s1)
    # s2 ya está en procesados cuando le toca ser seed → se saltea
    mock_llm.complete.assert_called_once()
    # store solo se llama una vez (el merge de s1+s2)
    mock_memory.store.assert_called_once()


# ---------------------------------------------------------------------------
# 14. Resumen con contadores correctos
# ---------------------------------------------------------------------------


async def test_summary_contains_counters(mock_llm, mock_memory, mock_embedder):
    seed = _entry("s1", "algo")
    neighbor = _entry("v1", "similar")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.88)]
    mock_memory.delete.return_value = neighbor

    action = {
        "action": "merge",
        "target_ids": ["v1"],
        "new_content": "fusionado",
        "new_relevance": 0.85,
        "new_tags": [],
    }
    from inaki.kernel.domain.llm_response import LLMResponse

    mock_llm.complete.return_value = LLMResponse.of_text(json.dumps([action]))
    mock_embedder.embed_passage.return_value = [0.2] * 384

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    result = await uc.execute()

    assert "1" in result  # merges
    assert "merge" in result.lower()


# ---------------------------------------------------------------------------
# 10. Caracterización (ISM-7): los recuerdos de scope ``user`` se reconcilian igual
# ---------------------------------------------------------------------------


async def test_reconciles_memories_of_user_scope(mock_llm, mock_memory, mock_embedder):
    """El scope ``("user", slug)`` es un scope como cualquier otro: no hace falta cambio.

    Reconcilia dentro del mismo scope, ignora vecinos de otro scope y el recuerdo nuevo
    conserva el scope del seed.
    """
    from inaki.kernel.domain.llm_response import LLMResponse

    seed = _entry("seed-1", "estoy enfermo", channel="user", chat_id="alberto")
    neighbor = _entry("vecino-1", "me recuperé", channel="user", chat_id="alberto")
    foreign = _entry("ajeno-1", "me recuperé", channel="telegram", chat_id="100")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (neighbor, 0.92), (foreign, 0.95)]
    mock_memory.delete.return_value = neighbor
    action = {
        "action": "merge",
        "target_ids": ["vecino-1"],
        "new_content": "Tuvo gripe y se recuperó",
        "new_relevance": 0.9,
        "new_tags": [],
    }
    mock_llm.complete.return_value = LLMResponse.of_text(json.dumps([action]))
    mock_embedder.embed_passage.return_value = [0.2] * 384

    uc = _make_uc(mock_llm, mock_memory, mock_embedder)
    await uc.execute()

    new_value = mock_memory.store.call_args.args[0]
    assert (new_value.channel, new_value.chat_id) == ("user", "alberto")
    mock_memory.delete.assert_called_once_with("vecino-1")


# ---------------------------------------------------------------------------
# Scope: the cluster never crosses agents
# ---------------------------------------------------------------------------


async def test_neighbors_are_searched_inside_the_agent_and_the_seed_scope(
    mock_llm, mock_memory, mock_embedder
):
    seed = _entry("seed-1", "me gusta el café", channel="user", chat_id="alberto")
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99)]

    await _make_uc(mock_llm, mock_memory, mock_embedder).execute()

    kwargs = mock_memory.search_with_scores.call_args.kwargs
    assert (kwargs["agent_id"], kwargs["channel"], kwargs["chat_id"]) == (
        "test",
        "user",
        "alberto",
    )


async def test_a_neighbor_of_another_agent_never_joins_the_cluster(
    mock_llm, mock_memory, mock_embedder
):
    seed = _entry("seed-1", "estoy enfermo con gripe")
    foreign = _entry("ajeno-1", "ya me recuperé de la gripe").model_copy(
        update={"agent_id": "anacleto"}
    )
    mock_memory.load_unreconciled.return_value = [seed]
    mock_memory.search_with_scores.return_value = [(seed, 0.99), (foreign, 0.95)]

    await _make_uc(mock_llm, mock_memory, mock_embedder).execute()

    mock_llm.complete.assert_not_called()
    mock_memory.mark_reconciled.assert_called_once_with(["seed-1"])
