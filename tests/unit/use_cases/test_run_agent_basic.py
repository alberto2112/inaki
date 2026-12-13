"""Tests unitarios para RunAgentUseCase — flujo básico."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from inaki.kernel.domain.skill import Skill
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.config import (
    AgentConfig,
    ChatHistoryConfig,
    EmbeddingConfig,
    LLMConfig,
    MemoriesConfig,
    SkillsConfig,
    ToolsConfig,
)
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role
from inaki.app.settings import build_run_agent_settings


@pytest.fixture
def use_case(
    agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )


@pytest.fixture
def use_case_without_trace(
    agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """Agente con ``chat_history.persist_tool_calls`` apagado (camino legacy).

    Con el flag activo —el default— la narración del tool loop viaja dentro del
    ``content`` del assistant del trace; persistir además el sink duplicaría. El
    camino en que el sink ES la única fuente solo existe con el flag apagado.
    """
    agent_config.chat_history.persist_tool_calls = False
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )


async def test_execute_returns_llm_response(use_case, mock_llm):
    mock_llm.complete.return_value = LLMResponse.of_text("Hola, soy Inaki")
    response = await use_case.execute("Hola")
    assert response == "Hola, soy Inaki"


async def test_execute_persists_user_and_assistant_messages(use_case, mock_llm, mock_history):
    mock_llm.complete.return_value = LLMResponse.of_text("Respuesta")
    await use_case.execute("Hola")

    calls = mock_history.append.call_args_list
    assert len(calls) == 2
    user_msg = calls[0].args[1]
    assistant_msg = calls[1].args[1]
    assert user_msg.role == Role.USER
    assert user_msg.content == "Hola"
    assert assistant_msg.role == Role.ASSISTANT
    assert assistant_msg.content == "Respuesta"


async def test_execute_loads_history_before_calling_llm(use_case, mock_history, mock_llm):
    existing = [Message(role=Role.USER, content="mensaje previo")]
    mock_history.load.return_value = existing
    await use_case.execute("nuevo mensaje")

    # assert_any_call (no _once_): tras in-flight-message-injection, el tool loop
    # también consulta history.load() en cada checkpoint para drenar mensajes
    # role=user nuevos. Lo que verificamos acá es que el use case haya llamado
    # con los kwargs correctos al menos una vez (la primera, antes del LLM).
    mock_history.load.assert_any_call("test", channel="", chat_id="")
    # El LLM recibe el historial cargado + el nuevo mensaje
    call_args = mock_llm.complete.call_args
    messages_passed = call_args.args[0]
    assert any(m.content == "mensaje previo" for m in messages_passed)
    assert any(m.content == "nuevo mensaje" for m in messages_passed)


async def test_execute_does_not_call_embed_query_when_routing_inactive(
    use_case, mock_embedder, mock_skills
):
    # Con semantic_routing_min_skills=10 y lista vacía de skills, el flag routing es falso → embed_query no se llama
    mock_skills.list_all.return_value = []
    await use_case.execute("test input")
    mock_embedder.embed_query.assert_not_called()


async def test_execute_does_not_call_memory_search(use_case, mock_memory):
    # memory.search ya no forma parte del hot path — el digest se lee de disco
    await use_case.execute("test")
    mock_memory.search.assert_not_called()


async def test_execute_persists_user_msg_before_llm_call_so_errors_dont_lose_input(
    use_case, mock_llm, mock_history
):
    """Si el LLM tira (timeout, 4xx, etc.), el user_msg debe quedar en el historial.

    Antes la persistencia del user_msg ocurría DESPUÉS del LLM call. Cualquier
    excepción del provider hacía que la pregunta del usuario se perdiera. Ahora
    la persistencia del user_msg precede al LLM call: el assistant message NO
    se persiste en el path de error, pero el user_msg sí.
    """
    from inaki.shared.errors import LLMError

    mock_llm.complete.side_effect = LLMError("DeepSeek HTTP error: ReadTimeout")

    with pytest.raises(LLMError):
        await use_case.execute("¿qué hora es?")

    # El user_msg está persistido. El assistant NO (porque el LLM falló).
    appended_messages = [call.args[1] for call in mock_history.append.call_args_list]
    assert len(appended_messages) == 1, (
        f"Esperaba solo el user_msg persistido, vinieron: {appended_messages}"
    )
    assert appended_messages[0].role == Role.USER
    assert appended_messages[0].content == "¿qué hora es?"


async def test_execute_does_not_persist_user_msg_when_ephemeral(use_case, mock_llm, mock_history):
    """En modo ephemeral nada se persiste, ni siquiera con error del LLM."""
    from inaki.shared.errors import LLMError

    mock_llm.complete.side_effect = LLMError("boom")

    with pytest.raises(LLMError):
        await use_case.execute("hola", ephemeral=True)

    mock_history.append.assert_not_called()


async def test_execute_with_origin_marks_the_persisted_prompt(use_case, mock_history):
    """A prompt the person did not write is still persisted (the LLM keeps it as
    context) but carries its origin; the reply stays unmarked."""
    from inaki.shared.message import MessageOrigin

    await use_case.execute("scheduled instruction", origin=MessageOrigin.SCHEDULER)

    appended = [call.args[1] for call in mock_history.append.call_args_list]
    assert [(m.role, m.content, m.origin) for m in appended][0] == (
        Role.USER,
        "scheduled instruction",
        MessageOrigin.SCHEDULER,
    )
    assert all(m.origin is None for m in appended if m.role == Role.ASSISTANT)


async def test_execute_without_origin_leaves_the_prompt_unmarked(use_case, mock_history):
    await use_case.execute("hola")

    user_rows = [
        c.args[1] for c in mock_history.append.call_args_list if c.args[1].role == Role.USER
    ]
    assert [m.origin for m in user_rows] == [None]


# ---------------------------------------------------------------------------
# Nuevos tests — Phase 4 (memory-digest-markdown)
# ---------------------------------------------------------------------------


def _make_use_case(
    overrides: dict,
    mock_llm,
    mock_memory,
    mock_embedder,
    mock_skills,
    mock_history,
    mock_tools,
    agent_dir: str = "",
) -> RunAgentUseCase:
    """Construye un RunAgentUseCase con AgentConfig parcialmente sobreescrita."""
    cfg = AgentConfig(
        id="test",
        name="Test Agent",
        description="Agente de test",
        system_prompt="Eres un asistente de test.",
        llm=LLMConfig(provider="openrouter", model="test-model"),
        embedding=EmbeddingConfig(provider="e5_onnx", model_dirname="models/test"),
        memories=overrides.get("memories", MemoriesConfig(db_filename=":memory:")),
        chat_history=ChatHistoryConfig(db_filename="/tmp/inaki_test/history.db"),
        skills=overrides.get("skills", SkillsConfig()),
        tools=overrides.get("tools", ToolsConfig()),
    )
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(cfg, agent_dir=agent_dir),
    )


async def test_embed_query_zero_calls_when_both_routing_flags_false(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """SC-01, FR-01, AC-01 — embed_query no se llama cuando ambos flags routing están inactivos."""
    # semantic_routing_min_skills=10, lista vacía → skills_routing_active=False
    # semantic_routing_min_tools=10,  schemas vacíos → tools_routing_active=False
    mock_skills.list_all.return_value = []
    mock_tools.get_schemas.return_value = []
    uc = _make_use_case(
        {
            "skills": SkillsConfig(semantic_routing_min_skills=10),
            "tools": ToolsConfig(semantic_routing_min_tools=10),
        },
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
    )
    await uc.execute("hola")
    assert mock_embedder.embed_query.call_count == 0


async def test_embed_query_called_when_skills_routing_active(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """SC-02, AC-01 — embed_query se llama cuando skills routing está activo."""
    # semantic_routing_min_skills=0 → con 1 skill la lista supera el umbral
    skill = Skill(id="s1", name="skill1", description="desc1")
    mock_skills.list_all.return_value = [skill]
    mock_skills.retrieve.return_value = [skill]
    mock_tools.get_schemas.return_value = []
    uc = _make_use_case(
        {
            "skills": SkillsConfig(semantic_routing_min_skills=0),
            "tools": ToolsConfig(semantic_routing_min_tools=10),
        },
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
    )
    await uc.execute("hola")
    assert mock_embedder.embed_query.call_count == 1


async def test_memory_search_not_called_in_execute(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools, agent_config
):
    """SC-07, FR-04, AC-02 — memory.search no se llama en execute."""
    mock_skills.list_all.return_value = []
    uc = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )
    await uc.execute("hola")
    assert mock_memory.search.call_count == 0


async def test_memory_search_not_called_in_inspect(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools, agent_config
):
    """SC-08, FR-04, AC-02 — memory.search no se llama en inspect."""
    mock_skills.list_all.return_value = []
    uc = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )
    await uc.inspect("hola")
    assert mock_memory.search.call_count == 0


async def test_digest_present_injected_into_system_prompt(
    tmp_path, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """SC-05, AC-03 — cuando el digest existe, su contenido aparece en el system prompt."""
    digest_file = tmp_path / "groups" / "telegram" / "1" / "digest.md"
    digest_file.parent.mkdir(parents=True)
    digest_file.write_text("# Test digest\n- [2026-04-09] Hello", encoding="utf-8")

    mock_skills.list_all.return_value = []
    mem_cfg = MemoriesConfig(db_filename=":memory:")
    uc = _make_use_case(
        {"memories": mem_cfg},
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
        agent_dir=str(tmp_path),
    )
    await uc.execute("hola", channel="telegram", chat_id="1")

    call_args = mock_llm.complete.call_args
    captured_prompt = call_args.args[1]
    assert "# Test digest" in captured_prompt
    assert "Hello" in captured_prompt


async def test_digest_absent_no_exception(
    tmp_path, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """SC-06, FR-10, SC-18, AC-03 — sin digest, no hay excepción y el system prompt no tiene placeholder."""
    mock_skills.list_all.return_value = []
    mem_cfg = MemoriesConfig(db_filename=":memory:")
    uc = _make_use_case(
        {"memories": mem_cfg},
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
        agent_dir=str(tmp_path),
    )
    # No debe lanzar excepción
    await uc.execute("hola", channel="telegram", chat_id="1")

    call_args = mock_llm.complete.call_args
    captured_prompt = call_args.args[1]
    assert "digest" not in captured_prompt.lower()
    assert "MISSING" not in captured_prompt


async def test_read_digest_swallows_oserror(
    tmp_path,
    mock_llm,
    mock_memory,
    mock_embedder,
    mock_skills,
    mock_history,
    mock_tools,
    agent_config,
):
    """NFR-03, FR-03 — _read_digest retorna '' y no propaga PermissionError."""
    mock_skills.list_all.return_value = []
    uc = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config, agent_dir=str(tmp_path)),
    )
    with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
        result = uc._read_digest(IdentityScope("telegram", "1"))
    assert result == ""


async def test_read_digest_returns_empty_on_unicode_decode_error(
    tmp_path,
    mock_llm,
    mock_memory,
    mock_embedder,
    mock_skills,
    mock_history,
    mock_tools,
    agent_config,
):
    """NFR-03 (archive fix, Warning 4) — _read_digest retorna '' y no propaga UnicodeDecodeError."""
    mock_skills.list_all.return_value = []
    uc = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config, agent_dir=str(tmp_path)),
    )
    with patch.object(
        Path,
        "read_text",
        side_effect=UnicodeDecodeError("utf-8", b"\xff\xfe", 0, 1, "invalid start byte"),
    ):
        result = uc._read_digest(IdentityScope("telegram", "1"))
    assert result == ""


async def test_inspect_result_has_memory_digest_not_memories(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools, agent_config
):
    """SC-17, AC-07 — InspectResult tiene memory_digest (str), no tiene memories."""
    mock_skills.list_all.return_value = []
    uc = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )
    result = await uc.inspect("hola")
    assert hasattr(result, "memory_digest") and isinstance(result.memory_digest, str)
    assert not hasattr(result, "memories")


# ---------------------------------------------------------------------------
# Task 6.1 — extra_sections thread-through
# ---------------------------------------------------------------------------


async def test_extra_system_sections_threaded_to_llm(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools, agent_config
):
    """
    Task 6.1 thread-through verification.

    When _extra_system_sections is set on RunAgentUseCase, the content MUST
    appear in the system_prompt passed to the LLM on the next execute() call.
    """
    mock_skills.list_all.return_value = []
    mock_tools.get_schemas.return_value = []
    mock_llm.complete.return_value = LLMResponse.of_text("ok")

    uc = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )

    # Simulate what wire_delegation does
    uc.set_extra_system_sections(["SECTION-TEST: discovery content here"])

    await uc.execute("hola")

    call_args = mock_llm.complete.call_args
    # LLM.complete(messages, system_prompt) — system_prompt is the second positional arg
    captured_prompt = call_args.args[1]
    assert "SECTION-TEST: discovery content here" in captured_prompt, (
        "extra_sections content must appear in the system prompt passed to the LLM"
    )


async def test_extra_system_sections_empty_by_default(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools, agent_config
):
    """
    When no extra sections are set, _extra_system_sections is empty and
    execute() works normally without any extra content in the prompt.
    """
    mock_skills.list_all.return_value = []
    mock_tools.get_schemas.return_value = []
    mock_llm.complete.return_value = LLMResponse.of_text("ok")

    uc = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )

    # No extra sections set — _extra_system_sections defaults to []
    assert uc._extra_system_sections == []

    # execute() must work normally
    result = await uc.execute("hola")
    assert result == "ok"


async def test_set_extra_system_sections_replaces_existing(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools, agent_config
):
    """
    set_extra_system_sections replaces the existing list (idempotent setter).
    The last set value is what appears in the system prompt.
    """
    mock_skills.list_all.return_value = []
    mock_tools.get_schemas.return_value = []
    mock_llm.complete.return_value = LLMResponse.of_text("ok")

    uc = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )

    uc.set_extra_system_sections(["FIRST-SECTION"])
    uc.set_extra_system_sections(["SECOND-SECTION"])

    await uc.execute("hola")

    captured_prompt = mock_llm.complete.call_args.args[1]
    assert "SECOND-SECTION" in captured_prompt
    assert "FIRST-SECTION" not in captured_prompt, (
        "First section must have been replaced by the second"
    )


# ---------------------------------------------------------------------------
# tools_override — usado por triggers agent_send del scheduler
# ---------------------------------------------------------------------------


async def test_execute_tools_override_forces_schemas_and_bypasses_rag(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """
    Cuando se provee ``tools_override``, ``run_tool_loop`` recibe esas schemas
    exactas y la selección routing de tools se bypasea (get_schemas_relevant NO se
    llama aunque el umbral routing esté activo).
    """
    mock_skills.list_all.return_value = []
    # Muchas tool schemas "reales" — normalmente activaría routing
    mock_tools.get_schemas.return_value = [{"name": f"tool_{i}"} for i in range(20)]
    mock_llm.complete.return_value = LLMResponse.of_text("ok")

    uc = _make_use_case(
        {"tools": ToolsConfig(semantic_routing_min_tools=5)},
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
    )

    override = [{"name": "solo_esta_tool"}]
    with patch(
        "inaki.kernel.run_agent.run_tool_loop", new=AsyncMock(return_value="ok")
    ) as mock_loop:
        await uc.execute("hola", tools_override=override)

    # routing de tools NO debe haberse disparado
    mock_tools.get_schemas_relevant.assert_not_called()
    # run_tool_loop recibe exactamente el override
    passed_schemas = mock_loop.call_args.kwargs["tool_schemas"]
    assert passed_schemas == override


async def test_execute_no_override_uses_full_schemas_when_routing_inactive(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """
    Sin ``tools_override``, el comportamiento previo se preserva: cuando routing
    de tools está inactivo, se usa ``get_schemas()`` completo.
    """
    mock_skills.list_all.return_value = []
    all_schemas = [{"name": "tool_a"}, {"name": "tool_b"}]
    mock_tools.get_schemas.return_value = all_schemas
    mock_llm.complete.return_value = LLMResponse.of_text("ok")

    uc = _make_use_case(
        {"tools": ToolsConfig(semantic_routing_min_tools=10)},  # umbral alto → routing inactivo
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
    )

    with patch(
        "inaki.kernel.run_agent.run_tool_loop", new=AsyncMock(return_value="ok")
    ) as mock_loop:
        await uc.execute("hola")

    mock_tools.get_schemas_relevant.assert_not_called()
    assert mock_loop.call_args.kwargs["tool_schemas"] == all_schemas


async def test_execute_tools_override_empty_list_disables_all_tools(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """
    ``tools_override=[]`` es distinto de ``None``: fuerza al agente a correr
    sin ninguna tool. Caso de uso: tarea programada que solo genera texto.
    """
    mock_skills.list_all.return_value = []
    mock_tools.get_schemas.return_value = [{"name": "tool_a"}]
    mock_llm.complete.return_value = LLMResponse.of_text("ok")

    uc = _make_use_case(
        {
            "tools": ToolsConfig(semantic_routing_min_tools=0)
        },  # routing activo si override fuera None
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
    )

    with patch(
        "inaki.kernel.run_agent.run_tool_loop", new=AsyncMock(return_value="ok")
    ) as mock_loop:
        await uc.execute("hola", tools_override=[])

    mock_tools.get_schemas_relevant.assert_not_called()
    assert mock_loop.call_args.kwargs["tool_schemas"] == []


# ---------------------------------------------------------------------------
# skip_marker: no se persiste la respuesta assistant cuando aparece el marker
# ---------------------------------------------------------------------------


async def test_skip_marker_does_not_persist_assistant_response(use_case, mock_history):
    """Si la respuesta contiene el ``skip_marker``, el assistant NO se appendea a
    history. Solo el user_msg queda persistido (para que el bot tenga contexto
    en el próximo turno). Garantiza que ``skip_persist`` corta el path correcto."""
    with patch(
        "inaki.kernel.run_agent.run_tool_loop",
        new=AsyncMock(return_value="__SKIP__"),
    ):
        await use_case.execute("pregunta al grupo", skip_marker="__SKIP__")

    # Solo el user_msg debería haberse persistido — el assistant SKIP no.
    appended_roles = [call.args[1].role for call in mock_history.append.call_args_list]
    assert Role.ASSISTANT not in appended_roles
    assert appended_roles.count(Role.USER) == 1


async def test_tolerant_skip_marker_does_not_persist_even_with_preamble(use_case, mock_history):
    """Detección case-insensitive + posicional: 'Ok, __SKIP__ no aporto nada'
    también suprime persistencia del assistant."""
    with patch(
        "inaki.kernel.run_agent.run_tool_loop",
        new=AsyncMock(return_value="Ok, __SKIP__ no aporto nada relevante."),
    ):
        await use_case.execute("pregunta al grupo", skip_marker="__SKIP__")

    appended_roles = [call.args[1].role for call in mock_history.append.call_args_list]
    assert Role.ASSISTANT not in appended_roles


async def test_skip_marker_does_not_persist_state(use_case, mock_history):
    """Cuando skip_persist se activa, save_state tampoco debe ser invocado —
    no contaminamos sticky_skills/sticky_tools con un turno que el bot decidió
    ignorar."""
    with patch(
        "inaki.kernel.run_agent.run_tool_loop",
        new=AsyncMock(return_value="__SKIP__"),
    ):
        await use_case.execute("pregunta al grupo", skip_marker="__SKIP__")

    mock_history.save_state.assert_not_called()


async def test_without_skip_marker_response_is_persisted(use_case, mock_history):
    """Control: sin ``skip_marker`` o con respuesta limpia, el assistant SÍ se
    persiste (garantiza que el guard no rompe el flow normal)."""
    with patch(
        "inaki.kernel.run_agent.run_tool_loop",
        new=AsyncMock(return_value="respuesta normal"),
    ):
        await use_case.execute("hola", skip_marker="__SKIP__")

    appended_roles = [call.args[1].role for call in mock_history.append.call_args_list]
    assert Role.ASSISTANT in appended_roles


# ---------------------------------------------------------------------------
# RecordingIntermediateSink: persistencia de los intermedios del tool loop
# ---------------------------------------------------------------------------
#
# Antes del fix, el texto que el LLM emite junto con tool_calls (narración en
# vivo — "ok, dejame revisar esto...") se entregaba al canal (Telegram,
# REST/CLI, scheduler) pero jamás quedaba en history.db: solo la respuesta
# final del turno se persistía. El usuario lo veía en el chat pero el propio
# agente perdía ese contexto en el próximo turno.
#
# Estos tests mockean ``run_tool_loop`` (igual que los de skip_marker arriba)
# con un side_effect que emite intermedios vía el sink recibido — así se
# prueba el wiring de ``_execute_turn`` en aislamiento, sin repetir la
# cobertura de la mecánica interna del loop real (eso ya vive en
# test_tool_loop.py, que queda sin tocar por este cambio).


class _RecordingSink:
    """Sink de test que registra en orden todos los mensajes emitidos."""

    def __init__(self) -> None:
        self.emitted: list[str] = []

    async def emit(self, text: str) -> None:
        self.emitted.append(text)


async def _tool_loop_with_intermediates(**kwargs):
    """Reemplaza run_tool_loop: emite 2 intermedios por el sink recibido y
    devuelve la respuesta final, simulando un turno con tool_calls."""
    sink = kwargs["intermediate_sink"]
    if sink is not None:
        await sink.emit("intermedio 1")
        await sink.emit("intermedio 2")
    return "respuesta final"


async def test_recording_intermediate_sink_accumulates_and_forwards_in_order():
    """Unidad: RecordingIntermediateSink guarda cada emit() en orden Y lo
    reenvía al sink interno — no reemplaza la entrega, solo la observa."""
    from inaki.kernel._turn_pipeline import RecordingIntermediateSink

    inner = _RecordingSink()
    wrapper = RecordingIntermediateSink(inner)

    await wrapper.emit("uno")
    await wrapper.emit("dos")

    assert wrapper.messages == ["uno", "dos"]
    assert inner.emitted == ["uno", "dos"]


async def test_intermediates_persisted_in_order_before_final_response(
    use_case_without_trace, mock_history
):
    """Los bloques emitidos vía intermediate_sink durante el tool loop quedan en
    history.db como Message(role=ASSISTANT), en el mismo orden en que se
    entregaron al canal, ANTES de la respuesta final.

    Camino ``persist_tool_calls=False``: el sink es la ÚNICA fuente de la
    narración (con el flag activo viaja dentro del trace — ver el fixture).
    """
    real_sink = _RecordingSink()

    with patch(
        "inaki.kernel.run_agent.run_tool_loop",
        new=AsyncMock(side_effect=_tool_loop_with_intermediates),
    ):
        response = await use_case_without_trace.execute(
            "hacé algo largo", intermediate_sink=real_sink
        )

    assert response == "respuesta final"
    # El sink real sigue recibiendo cada emit() — la entrega en vivo no cambia.
    assert real_sink.emitted == ["intermedio 1", "intermedio 2"]

    appended = [call.args[1] for call in mock_history.append.call_args_list]
    assert [m.content for m in appended] == [
        "hacé algo largo",
        "intermedio 1",
        "intermedio 2",
        "respuesta final",
    ]
    assert [m.role for m in appended] == [
        Role.USER,
        Role.ASSISTANT,
        Role.ASSISTANT,
        Role.ASSISTANT,
    ]


async def test_intermediates_not_persisted_in_ephemeral_mode(use_case, mock_history):
    """ephemeral=True no debe dejar ni los intermedios ni la respuesta final —
    la entrega en vivo sigue ocurriendo, solo cambia la persistencia."""
    real_sink = _RecordingSink()

    with patch(
        "inaki.kernel.run_agent.run_tool_loop",
        new=AsyncMock(side_effect=_tool_loop_with_intermediates),
    ):
        await use_case.execute("hacé algo largo", intermediate_sink=real_sink, ephemeral=True)

    assert real_sink.emitted == ["intermedio 1", "intermedio 2"]
    mock_history.append.assert_not_called()


async def test_intermediates_not_persisted_with_skip_marker(use_case, mock_history):
    """Si la respuesta final activa skip_persist, tampoco quedan los intermedios
    — mismo criterio que la respuesta final (evita ruido de tareas __SKIP__)."""
    real_sink = _RecordingSink()

    async def _tool_loop_skip(**kwargs):
        sink = kwargs["intermediate_sink"]
        if sink is not None:
            await sink.emit("reviso el calendario...")
        return "__SKIP__"

    with patch(
        "inaki.kernel.run_agent.run_tool_loop",
        new=AsyncMock(side_effect=_tool_loop_skip),
    ):
        await use_case.execute(
            "pregunta al grupo", intermediate_sink=real_sink, skip_marker="__SKIP__"
        )

    appended_roles = [call.args[1].role for call in mock_history.append.call_args_list]
    assert Role.ASSISTANT not in appended_roles
    assert appended_roles.count(Role.USER) == 1


def _uc_with_routing(mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools):
    skill = Skill(id="s1", name="skill1", description="desc1")
    mock_skills.list_all.return_value = [skill]
    mock_skills.retrieve.return_value = [skill]
    mock_tools.get_schemas.return_value = []
    return _make_use_case(
        {
            "skills": SkillsConfig(semantic_routing_min_skills=0),
            "tools": ToolsConfig(semantic_routing_min_tools=10),
        },
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
    )


async def test_history_derived_with_explicit_query_routes_only_by_it(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """El flush de grupo en ``mention``: el batch trae contexto persistido sin turno,
    pero el embedding del routing es solo lo que se le dirigió al agente."""
    mock_history.load.return_value = [
        Message(role=Role.USER, content="marta said: ganó River 2 a 0"),
        Message(role=Role.USER, content="pedro said: @inaki_bot ¿quién ganó?"),
    ]
    uc = _uc_with_routing(
        mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
    )

    await uc.execute(query="pedro said: @inaki_bot ¿quién ganó?")

    mock_embedder.embed_query.assert_awaited_once_with("pedro said: @inaki_bot ¿quién ganó?")


async def test_history_derived_without_trailing_aborts_even_with_query(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """La query explícita no reemplaza la condición de correr: sin trailing role=user
    (otro flush ya consumió el batch) el turno se aborta igual."""
    mock_history.load.return_value = [Message(role=Role.ASSISTANT, content="ya respondí")]
    uc = _uc_with_routing(
        mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
    )

    assert await uc.execute(query="algo") == ""
    mock_llm.complete.assert_not_called()
