"""Delegación de punta a punta: ``_wire_delegation`` + la cola real + el hijo efímero real.

Los agentes se arman como los arma el ensamblador (``_Draft``, sin IO: LLM y embedder falsos,
registro de tools y use cases reales). El padre delega, cierra su turno y el resultado llega
después como ``[bg-N]``. Los modos de fallo del hijo están en ``test_background_queue*.py``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from inaki.agents.delegation.background_queue import BackgroundDelegationQueueAdapter
from inaki.agents.delegation.result_contract import RESULT_FORMAT_FOOTER
from inaki.tools.registry import ToolRegistry
from inaki.kernel.domain.agent_settings import OneShotSettings
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.delegation_result import DelegationResult
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.turn_tracer_port import NullTurnTracer
from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase
from inaki.config import (
    AgentConfig,
    AgentDelegationConfig,
    ChatHistoryConfig,
    DelegationConfig,
    EmbeddingConfig,
    GlobalConfig,
    LLMConfig,
    MemoriesConfig,
    ProviderConfig,
)
from inaki.app.assembly import _Draft, _wire_delegation, child_resolver
from inaki.memory.wiring import MemoryJobs
from tests.app.conftest import FakeRegistry
from inaki.app.settings import build_run_agent_settings
from inaki.shared.message import Role

# ===========================================================================
# Shared helpers and fixtures
# ===========================================================================


class FakeEmbedder:
    """Minimal embedder — no real model needed."""

    async def embed_passage(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0]

    async def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0]


def _make_agent_config(
    agent_id: str,
    delegation_enabled: bool,
    allowed_targets: list[str] | None = None,
    description: str | None = None,
) -> AgentConfig:
    """
    Build a minimal valid AgentConfig. All non-required fields default.
    delegation.enabled=False → no delegate tool wired.
    delegation.enabled=True  → wire_delegation will register delegate tool.
    """
    return AgentConfig(
        id=agent_id,
        name=agent_id.capitalize(),
        description=description or f"Integration test agent {agent_id}",
        system_prompt=f"You are {agent_id}.",
        llm=LLMConfig(provider="openrouter", model="test-model"),
        embedding=EmbeddingConfig(provider="e5_onnx", model_dirname="models/test"),
        memories=MemoriesConfig(db_filename=":memory:"),
        chat_history=ChatHistoryConfig(db_filename="/tmp/inaki_test/integ_history.db"),
        delegation=AgentDelegationConfig(
            enabled=delegation_enabled,
            allowed_targets=allowed_targets or [],
        ),
        providers={"openrouter": ProviderConfig(api_key="test-key")},
    )


def _make_global_config(
    max_iterations_per_sub: int = 10,
    timeout_seconds: int = 60,
) -> GlobalConfig:
    from inaki.config import (
        AppConfig,
        SchedulerConfig,
        SkillsConfig,
        ToolsConfig,
        WorkspaceConfig,
    )

    return GlobalConfig(
        app=AppConfig(ext_dirs=[]),
        llm=LLMConfig(provider="openrouter", model="test-model"),
        embedding=EmbeddingConfig(provider="e5_onnx", model_dirname="models/test"),
        memories=MemoriesConfig(db_filename=":memory:"),
        chat_history=ChatHistoryConfig(db_filename="/tmp/inaki_test/integ_history.db"),
        skills=SkillsConfig(),
        tools=ToolsConfig(),
        scheduler=SchedulerConfig(),
        workspace=WorkspaceConfig(),
        delegation=DelegationConfig(
            max_iterations_per_sub=max_iterations_per_sub,
            timeout_seconds=timeout_seconds,
        ),
        providers={"openrouter": ProviderConfig(api_key="test-key")},
    )


def _make_scripted_llm(responses: list[LLMResponse | str]) -> AsyncMock:
    """
    Return a mock LLM whose complete() method yields scripted responses in order.
    Raises AssertionError if called more times than responses are available.

    Cada entrada puede ser un ``LLMResponse`` directamente o un ``str`` (se
    envuelve en ``LLMResponse.of_text`` por conveniencia).
    """
    llm = AsyncMock()
    call_count = [0]

    normalized: list[LLMResponse] = [
        r if isinstance(r, LLMResponse) else LLMResponse.of_text(r) for r in responses
    ]

    async def _complete(messages, system_prompt, tools=None):
        idx = call_count[0]
        call_count[0] += 1
        if idx >= len(normalized):
            raise AssertionError(
                f"LLM mock called {call_count[0]} times but only "
                f"{len(normalized)} response(s) scripted."
            )
        return normalized[idx]

    llm.complete.side_effect = _complete
    return llm


def _make_dummy_tool(name: str) -> MagicMock:
    """Create a minimal tool mock that satisfies ITool interface."""
    tool = MagicMock()
    tool.name = name
    tool.description = f"Dummy tool {name}"
    tool.parameters_schema = {"type": "object", "properties": {}}
    return tool


def _build_container(
    agent_config: AgentConfig,
    global_config: GlobalConfig,
    llm: AsyncMock,
    extra_tools: list[MagicMock] | None = None,
) -> _Draft:
    """Un agente EN CONSTRUCCIÓN como lo arma la pasada 1 del ensamblador, sin IO:
    fakes para LLM/embedder, registro de tools y use cases reales."""
    embedder = FakeEmbedder()
    tools = ToolRegistry(embedder=embedder)
    tools.register(_make_dummy_tool("dummy_tool"))
    for t in extra_tools or []:
        tools.register(t)
    run_agent = RunAgentUseCase(
        llm=llm,
        memory=AsyncMock(search=AsyncMock(return_value=[])),
        embedder=embedder,
        skills=AsyncMock(list_all=AsyncMock(return_value=[]), retrieve=AsyncMock(return_value=[])),
        history=AsyncMock(
            load=AsyncMock(return_value=[]),
            append=AsyncMock(return_value=1),
            load_state=AsyncMock(return_value=ConversationState()),
            save_state=AsyncMock(),
            load_identity=AsyncMock(return_value=None),
            save_identity=AsyncMock(),
            last_row_id=AsyncMock(return_value=1),
            load_user_messages_since=AsyncMock(return_value=(1, [])),
        ),
        tools=tools,
        settings=build_run_agent_settings(agent_config),
    )
    one_shot = RunAgentOneShotUseCase(
        llm=llm,
        tools=tools,
        settings=OneShotSettings(
            agent_id=agent_config.id,
            system_prompt=agent_config.system_prompt,
            circuit_breaker_threshold=agent_config.tools.circuit_breaker_threshold,
        ),
    )
    return _Draft(
        cfg=agent_config,
        llm=llm,
        embedder=embedder,
        memory=AsyncMock(),
        history=AsyncMock(),
        skills=AsyncMock(),
        tools=tools,
        knowledge=MagicMock(),
        transcribe_audio=None,
        run_agent=run_agent,
        run_agent_one_shot=one_shot,
        conversation=ConversationHistory(AsyncMock(), agent_config.id),
        jobs=MemoryJobs(None, None),
        scope_registry=MagicMock(),
        tracer=NullTurnTracer(),
        digest=MagicMock(),
        workspace=Path("workspace-falso"),
    )


class _Parent:
    """Dispatcher falso hacia el padre: guarda cada ``[bg-N] ...`` que se le entrega."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.arrived = asyncio.Event()

    async def dispatch(self, **kwargs) -> str:
        self.prompts.append(kwargs["prompt"])
        self.arrived.set()
        return ""


def _wire(parent: _Draft, global_config: GlobalConfig, *, child: _Draft, raw: dict) -> None:
    """La pasada 3 del ensamblador para ``parent``, con ``child`` como sub-agente de delta
    ``raw`` y la cola real resolviendo al hijo con el resolver de producción."""
    registry = FakeRegistry([parent.cfg], [child.cfg], raw={child.cfg.id: raw})
    caller = SimpleNamespace(
        agent_config=parent.cfg, llm=parent.llm, tools=parent.tools, tracer=parent.tracer
    )
    queue = BackgroundDelegationQueueAdapter(
        dispatcher=_Parent(),  # type: ignore[arg-type]
        one_shot_resolver=child_resolver(registry, {parent.cfg.id: caller}),  # type: ignore[arg-type, dict-item]
    )
    harness = SimpleNamespace(background_queue=queue)
    drafts = {parent.cfg.id: parent, child.cfg.id: child}
    _wire_delegation(parent, registry, drafts, harness)  # type: ignore[arg-type]


async def _delegate(parent: _Draft, text: str) -> tuple[str, str]:
    """Corre el turno del padre y espera al hijo: ``(respuesta del padre, [bg-N] ...)``."""
    queue = parent.tools._tools["delegate"]._queue  # type: ignore[attr-defined]
    await queue.start()
    try:
        answer = await parent.run_agent.execute(text)
        await asyncio.wait_for(queue._dispatcher.arrived.wait(), timeout=5.0)
    finally:
        await queue.stop()
    return answer, queue._dispatcher.prompts[0]


def _minimal_sub_delta(child: _Draft) -> dict:
    """Delta crudo mínimo de un sub-agente (lo que daría ``registry.get_sub_agent_raw``).

    Solo identidad + prompt → SIN bloque ``llm`` → el hijo efímero HEREDA el llm del
    caller (default C). Para testear override, pasá un ``sub_delta`` con ``llm``.
    """
    cfg = child.cfg
    return {
        "id": cfg.id,
        "name": cfg.name,
        "description": cfg.description,
        "system_prompt": cfg.system_prompt,
    }


def _wire_both(
    parent: _Draft,
    child: _Draft,
    global_config: GlobalConfig,
    *,
    sub_delta: dict | None = None,
) -> None:
    """El padre recibe al hijo como sub-agente disponible (discovery + allow-list) con su
    delta crudo. La delegación construye una instancia EFÍMERA contra el caller; el
    borrador del hijo solo sirve para el fallback de la discovery section y su ``llm``
    NO se usa (el efímero hereda el del padre). Pasá ``sub_delta`` para forzar override."""
    delta = sub_delta if sub_delta is not None else _minimal_sub_delta(child)
    _wire(parent, global_config, child=child, raw=delta)


def _tool_call_response(agent_id: str, task: str) -> LLMResponse:
    """Build a scripted LLM response that represents a delegate tool call."""
    return LLMResponse(
        text_blocks=[],
        tool_calls=[
            {
                "function": {
                    "name": "delegate",
                    "arguments": json.dumps({"agent_id": agent_id, "task": task}),
                }
            }
        ],
        raw="",
    )


def _valid_child_response(
    status: str = "success",
    summary: str = "Task done",
    details: str | None = None,
    reason: str | None = None,
) -> str:
    """Build a valid child LLM response with a trailing ```json``` block."""
    data: dict = {"status": status, "summary": summary}
    if details is not None:
        data["details"] = details
    if reason is not None:
        data["reason"] = reason
    block = f"```json\n{json.dumps(data)}\n```"
    return f"I completed the task.\n\n{block}"


def _scripted_parent_llm(
    *,
    target: str = "child",
    task: str = "do something",
    child: object = None,
    final: str | LLMResponse = "Final answer.",
) -> AsyncMock:
    """LLM del parent que TAMBIÉN sirve los turnos del hijo (que hereda este mismo llm
    bajo C). Discrimina por schemas: si ``delegate`` está en ``tools`` → turno del PARENT
    (1ro = ``delegate(target, task)``, 2do = ``final``); si no → turno del HIJO, donde
    ``child`` define el comportamiento:

    - ``str`` / ``LLMResponse`` → respuesta del hijo (sin tool calls).
    - ``BaseException`` → el turno del hijo lanza (child_exception).
    - ``("sleep", seg)`` → duerme (para timeout).
    - ``("loop", LLMResponse)`` → devuelve siempre ese tool_call (para max_iterations).
    - ``None`` → el hijo nunca se alcanza (target_not_allowed / unknown_agent).
    """
    llm = AsyncMock()
    state = {"delegated": False}
    delegate_resp = _tool_call_response(target, task)
    final_resp = final if isinstance(final, LLMResponse) else LLMResponse.of_text(final)
    child_text: LLMResponse | None = None
    if isinstance(child, LLMResponse):
        child_text = child
    elif isinstance(child, str):
        child_text = LLMResponse.of_text(child)

    async def _complete(messages, system_prompt, tools=None):
        names = {t.get("function", {}).get("name") for t in (tools or [])}
        if "delegate" in names:  # turno del PARENT
            if not state["delegated"]:
                state["delegated"] = True
                return delegate_resp
            return final_resp
        # turno del HIJO (la tool delegate la filtra el OneShot — REQ-DG-9)
        if isinstance(child, BaseException):
            raise child
        if isinstance(child, tuple) and child and child[0] == "sleep":
            await asyncio.sleep(child[1])
            return LLMResponse.of_text("never reached")
        if isinstance(child, tuple) and child and child[0] == "loop":
            return child[1]
        return child_text

    llm.complete.side_effect = _complete
    return llm


def _child_turn_calls(parent_llm: AsyncMock) -> list:
    """Llamadas a ``parent_llm`` que fueron turnos del HIJO (sin ``delegate`` en schemas).

    Bajo C el hijo efímero hereda el llm del parent, así que sus turnos aparecen en el
    ``call_args_list`` del ``parent_llm`` — distinguibles porque el OneShot filtra
    ``delegate`` de los schemas (REQ-DG-9).
    """
    out = []
    for call in parent_llm.complete.call_args_list:
        tools = call.kwargs.get("tools") or []
        names = {t.get("function", {}).get("name") for t in tools}
        if "delegate" not in names:
            out.append(call)
    return out


# ===========================================================================
# Task 7.1 — End-to-end happy path (REQ-DG-4)
# ===========================================================================


async def test_happy_path_end_to_end():
    """El padre delega y cierra su turno sin esperar; el resultado del hijo llega después."""
    global_cfg = _make_global_config(max_iterations_per_sub=10, timeout_seconds=60)

    # Bajo C el hijo efímero hereda el llm del parent → el MISMO parent_llm sirve el turno
    # del hijo. _scripted_parent_llm intercala: delegate → child_response → final.
    parent_llm = _scripted_parent_llm(
        target="child",
        task="compute the sum of 2 and 2",
        child=_valid_child_response(
            status="success",
            summary="2 + 2 = 4",
            details="Computed by basic arithmetic.",
        ),
        final="I delegated it.",
    )

    parent_cfg = _make_agent_config(
        agent_id="parent",
        delegation_enabled=True,
        allowed_targets=["child"],
        description="Coordinator agent",
    )
    child_cfg = _make_agent_config(
        agent_id="child",
        delegation_enabled=True,
        allowed_targets=[],
        description="Arithmetic specialist",
    )

    parent_container = _build_container(parent_cfg, global_cfg, parent_llm)
    # El llm del container del hijo NO se usa bajo C (el efímero hereda el del parent):
    # un sentinela que lanza si se invoca prueba ese invariante.
    child_container = _build_container(child_cfg, global_cfg, _make_scripted_llm([]))

    _wire_both(parent_container, child_container, global_cfg)

    result, delivered = await _delegate(parent_container, "What is 2 + 2?")

    # Assertion 1: el turno del padre cerró con su propia respuesta
    assert result == "I delegated it."

    # Assertion 2: parent_llm called 3 veces (delegate + turno del hijo heredado + final)
    assert parent_llm.complete.call_count == 3, (
        f"parent_llm must be called 3 times (delegate, child turn, final). "
        f"Called: {parent_llm.complete.call_count}"
    )

    # Assertion 3: hubo EXACTAMENTE un turno del hijo (sin 'delegate' en schemas)
    child_calls = _child_turn_calls(parent_llm)
    assert len(child_calls) == 1, f"Debe haber 1 turno del hijo. Hubo: {len(child_calls)}"

    # Assertion 4: el turno del hijo lleva RESULT_FORMAT_FOOTER (6.2 wired)
    child_system_prompt = child_calls[0].args[1]
    assert RESULT_FORMAT_FOOTER in child_system_prompt, (
        "El system prompt del hijo debe contener RESULT_FORMAT_FOOTER (task 6.2)"
    )

    # Assertion 5: los schemas del turno del hijo NO incluyen 'delegate' (REQ-DG-9)
    child_schema_names = [
        s.get("function", {}).get("name") for s in (child_calls[0].kwargs.get("tools") or [])
    ]
    assert "delegate" not in child_schema_names, (
        f"Los schemas del hijo NO deben incluir 'delegate' (REQ-DG-9). Got: {child_schema_names}"
    )

    # Assertion 6: el system prompt del parent contiene el id del hijo (discovery, 6.1)
    parent_first_system_prompt = parent_llm.complete.call_args_list[0].args[1]
    assert "child" in parent_first_system_prompt, (
        "El system prompt del parent debe nombrar al sub-agente 'child' (discovery, task 6.1)"
    )

    # Assertion 7: lo que recibió la tool es "encolada"; el resultado vuelve como [bg-N]
    queued = next(
        m
        for call in parent_llm.complete.call_args_list
        for m in call.args[0]
        if m.role is Role.TOOL
    )
    assert DelegationResult.model_validate_json(queued.content).summary == "Delegation queued"
    assert delivered.startswith("[bg-") and "success: 2 + 2 = 4" in delivered
    assert "Computed by basic arithmetic." in delivered


async def test_target_outside_allow_list_never_reaches_the_child():
    global_cfg = _make_global_config()
    parent_cfg = _make_agent_config("parent", True, ["child"])
    parent_llm = _make_scripted_llm([_tool_call_response("evil_agent", "x"), "No pude."])
    parent = _build_container(parent_cfg, global_cfg, parent_llm)
    child = _build_container(_make_agent_config("child", True), global_cfg, _make_scripted_llm([]))
    _wire_both(parent, child, global_cfg)

    await parent.run_agent.execute("do something")

    rejected = parent_llm.complete.call_args_list[-1].args[0][-1]
    assert DelegationResult.model_validate_json(rejected.content).reason == "target_not_allowed"


# ===========================================================================
# Task 7.3 — Sub-agent schema excludes delegate tool (REQ-DG-9 dedicated)
# ===========================================================================


async def test_req_dg9_child_schemas_exclude_delegate_even_when_child_has_delegation_enabled():
    """
    Task 7.3 / REQ-DG-9 dedicated test.

    Con el nuevo modelo, los sub-agentes NO reciben el tool 'delegate' en el wiring
    (wire_delegation es no-op para el child porque no se pasan sub_agent_ids).
    REQ-DG-9 se satisface en dos capas: (1) no hay tool en el registry del hijo,
    (2) RunAgentOneShotUseCase filtra 'delegate' aunque llegara por otra vía.

    This test asserts:
    5. Child registry does NOT have 'delegate' (nueva garantía por wiring).
    5b. El LLM del hijo no recibe 'delegate' en los schemas (doble garantía).
    6. El parent SÍ tiene 'delegate' en sus schemas (solo en el conversational path).
    """
    global_cfg = _make_global_config(max_iterations_per_sub=10, timeout_seconds=60)

    parent_cfg = _make_agent_config(
        agent_id="parent",
        delegation_enabled=True,
        allowed_targets=["child"],
        description="Coordinator",
    )
    child_cfg = _make_agent_config(
        agent_id="child",
        delegation_enabled=True,
        allowed_targets=[],
        description="Sub-agent with delegation enabled",
    )

    # Parent delega → turno del hijo (heredado) → final. Un solo parent_llm bajo C.
    parent_llm = _scripted_parent_llm(
        target="child",
        task="compute something",
        child=_valid_child_response(status="success", summary="Computed successfully."),
        final="The child computed the result.",
    )

    parent_container = _build_container(parent_cfg, global_cfg, parent_llm)
    child_container = _build_container(child_cfg, global_cfg, _make_scripted_llm([]))
    _wire_both(parent_container, child_container, global_cfg)

    # Assertion 5: el container del hijo NO tiene 'delegate' (wire_delegation no-op para subs).
    assert "delegate" not in child_container.tools._tools, (
        "REQ-DG-9: child must NOT have 'delegate' tool in its registry "
        "(sub-agents never get the delegate tool wired)"
    )
    # Precondición: el parent sí tiene 'delegate'
    assert "delegate" in parent_container.tools._tools, (
        "Precondition: parent must have 'delegate' tool in its registry"
    )

    result, _ = await _delegate(parent_container, "Do something complex")

    # Assertion 5b: el turno del hijo (heredado) corrió SIN 'delegate' en los schemas.
    child_calls = _child_turn_calls(parent_llm)
    assert len(child_calls) == 1, f"Debe haber 1 turno del hijo. Hubo: {len(child_calls)}"
    child_schema_names = [
        s.get("function", {}).get("name") for s in (child_calls[0].kwargs.get("tools") or [])
    ]
    assert "delegate" not in child_schema_names, (
        f"REQ-DG-9: los schemas del hijo NO deben incluir 'delegate'. Got: {child_schema_names}"
    )
    assert len(child_schema_names) >= 1, (
        "El hijo debe tener al menos un schema no-delegate (dummy_tool del caller)"
    )

    # Assertion 6: la 1ra llamada del parent SÍ recibió 'delegate' en schemas.
    parent_schema_names = [
        s.get("function", {}).get("name")
        for s in (parent_llm.complete.call_args_list[0].kwargs.get("tools") or [])
    ]
    assert "delegate" in parent_schema_names, (
        f"Los schemas del parent DEBEN incluir 'delegate' (es agente conversacional). "
        f"Got: {parent_schema_names}"
    )

    # Sanity: la cadena de delegación tuvo éxito
    assert result == "The child computed the result."


async def test_req_dg9_overlap_from_71_reconfirmed_in_73():
    """
    Task 7.3 corollary: confirm REQ-DG-9 is satisfied even in the basic
    delegation case (child with delegation.enabled=False but one-shot still
    filters delegate from schemas).

    This mirrors the 7.1 assertion #5 but as a standalone 7.3-context test.
    """
    global_cfg = _make_global_config()
    parent_cfg = _make_agent_config(
        agent_id="parent", delegation_enabled=True, allowed_targets=["child"]
    )
    child_cfg = _make_agent_config(agent_id="child", delegation_enabled=True, allowed_targets=[])

    parent_llm = _scripted_parent_llm(
        target="child",
        task="a simple task",
        child=_valid_child_response(status="success", summary="Simple task done."),
        final="Done.",
    )

    parent_container = _build_container(parent_cfg, global_cfg, parent_llm)
    child_container = _build_container(child_cfg, global_cfg, _make_scripted_llm([]))
    _wire_both(parent_container, child_container, global_cfg)

    await _delegate(parent_container, "Do a simple task")

    # El turno del hijo (heredado) corrió SIN 'delegate' en los schemas.
    child_calls = _child_turn_calls(parent_llm)
    assert len(child_calls) == 1, f"Debe haber 1 turno del hijo. Hubo: {len(child_calls)}"
    child_schema_names = [
        s.get("function", {}).get("name") for s in (child_calls[0].kwargs.get("tools") or [])
    ]
    assert "delegate" not in child_schema_names, (
        f"REQ-DG-9: los schemas del hijo NO deben incluir 'delegate'. Got: {child_schema_names}"
    )


# ===========================================================================
# Batch 8 — Latent bug fix: child with delegation.enabled=False can be target
# ===========================================================================


async def test_child_with_delegation_disabled_can_be_delegation_target(tmp_path):
    """
    Batch 8 regression test: a child with delegation.enabled=False MUST be a valid
    delegation target after the run_agent_one_shot decoupling fix.

    Before the fix: DelegateTool.execute read container.run_agent_one_shot, which was
    only set in wire_delegation when delegation.enabled=True. A disabled child would
    AttributeError at runtime.

    After the fix: run_agent_one_shot is constructed in _Borrador.__init__
    unconditionally, so a disabled child can be a delegation target.

    Setup:
    - parent: delegation.enabled=True, allowed_targets=["worker"]
    - worker: delegation.enabled=False (NOT just allowed_targets=[] — actually disabled)

    Assertions:
    1. parent.execute() returns without raising (no AttributeError)
    2. DelegationResult from the delegate tool call has status="success"
    3. worker container has run_agent_one_shot set (sanity check)
    4. worker tool registry does NOT contain a 'delegate' tool (REQ-DG-1 preserved)
    """
    global_cfg = _make_global_config(max_iterations_per_sub=10, timeout_seconds=60)

    parent_cfg = _make_agent_config(
        agent_id="parent",
        delegation_enabled=True,
        allowed_targets=["worker"],
        description="Coordinator",
    )
    # delegation.enabled=False: wire_delegation is a no-op → no 'delegate' tool registered
    worker_cfg = _make_agent_config(
        agent_id="worker",
        delegation_enabled=False,
        description="Worker with delegation disabled",
    )

    parent_llm = _scripted_parent_llm(
        target="worker",
        task="do the thing",
        child=_valid_child_response(status="success", summary="done"),
        final="The worker completed the task.",
    )

    parent_container = _build_container(parent_cfg, global_cfg, parent_llm)
    # El llm del worker NO se usa bajo C (el efímero hereda el del parent): sentinela.
    worker_container = _build_container(worker_cfg, global_cfg, _make_scripted_llm([]))

    # Bajo C el flag delegation del worker es IRRELEVANTE para ser target: el hijo efímero
    # se construye desde el delta (get_sub_agent_raw), no desde el run_agent_one_shot
    # pre-built del worker. _wire_both provee el get_sub_agent_raw del worker.
    _wire_both(parent_container, worker_container, global_cfg)

    # Assertion 3: el worker igual tiene run_agent_one_shot (se construye en __init__)
    assert hasattr(worker_container, "run_agent_one_shot"), (
        "worker must have run_agent_one_shot even with delegation.enabled=False"
    )
    assert isinstance(worker_container.run_agent_one_shot, RunAgentOneShotUseCase), (
        "worker.run_agent_one_shot must be a RunAgentOneShotUseCase instance"
    )

    # Assertion 4: el worker NO tiene 'delegate' en su registry (REQ-DG-1 preserved)
    assert "delegate" not in worker_container.tools._tools, (
        "worker must NOT have the 'delegate' tool when delegation.enabled=False (REQ-DG-1)"
    )

    _, delivered = await _delegate(parent_container, "Delegate a task to worker")
    assert "success: done" in delivered


# ===========================================================================
# T9 — Herencia per-delegación (el comportamiento central de C)
# ===========================================================================


async def test_same_sub_def_inherits_each_callers_llm():
    """
    Núcleo de C: la MISMA definición de sub-agente, delegada por P y por Q, hereda el
    LLM de CADA caller (no uno fijo). El hijo efímero corre sobre el ``_llm`` del parent;
    el ``_llm`` del container pre-built del sub NUNCA se usa (sentinela que lanza).
    """
    global_cfg = _make_global_config()
    sub_delta = {"id": "s", "name": "S", "description": "Sub compartido", "system_prompt": "Sos S."}
    s_cfg = _make_agent_config(agent_id="s", delegation_enabled=True, allowed_targets=[])

    # P delega S
    p_llm = _scripted_parent_llm(
        target="s", task="t", child=_valid_child_response(summary="from P"), final="P done"
    )
    p_cfg = _make_agent_config(agent_id="P", delegation_enabled=True, allowed_targets=["s"])
    p = _build_container(p_cfg, global_cfg, p_llm)
    s_for_p = _build_container(
        s_cfg, global_cfg, _make_scripted_llm([])
    )  # llm del sub: jamás usado
    _wire_both(p, s_for_p, global_cfg, sub_delta=sub_delta)
    await _delegate(p, "ask P")

    # Q delega la MISMA def S
    q_llm = _scripted_parent_llm(
        target="s", task="t", child=_valid_child_response(summary="from Q"), final="Q done"
    )
    q_cfg = _make_agent_config(agent_id="Q", delegation_enabled=True, allowed_targets=["s"])
    q = _build_container(q_cfg, global_cfg, q_llm)
    s_for_q = _build_container(s_cfg, global_cfg, _make_scripted_llm([]))
    _wire_both(q, s_for_q, global_cfg, sub_delta=sub_delta)
    await _delegate(q, "ask Q")

    # Cada caller sirvió el turno del hijo con SU propio llm (herencia per-caller).
    assert len(_child_turn_calls(p_llm)) == 1, "el llm de P debe haber servido el turno del hijo"
    assert len(_child_turn_calls(q_llm)) == 1, "el llm de Q debe haber servido el turno del hijo"


async def test_sub_llm_override_builds_new_llm_via_factory():
    """
    Si el delta del sub OVERRIDEA ``llm`` (≠ al del caller), el hijo NO hereda la instancia
    del parent: ``build_ephemeral_child`` construye una nueva vía ``LLMProviderFactory`` (con
    los providers heredados del caller). El parent_llm solo sirve los turnos del PARENT.
    """
    global_cfg = _make_global_config()
    sub_delta = {
        "id": "s",
        "name": "S",
        "description": "Sub con llm propio",
        "system_prompt": "Sos S.",
        "llm": {"model": "sub-distinct-model"},  # override → difiere del parent → factory
    }
    s_cfg = _make_agent_config(agent_id="s", delegation_enabled=True, allowed_targets=[])

    parent_llm = _make_scripted_llm(
        [_tool_call_response("s", "t"), "P done"]
    )  # solo turnos del parent
    override_llm = _make_scripted_llm([_valid_child_response(summary="from sub's own llm")])

    p_cfg = _make_agent_config(agent_id="P", delegation_enabled=True, allowed_targets=["s"])
    p = _build_container(p_cfg, global_cfg, parent_llm)
    s_container = _build_container(s_cfg, global_cfg, _make_scripted_llm([]))
    _wire_both(p, s_container, global_cfg, sub_delta=sub_delta)

    with patch(
        "inaki.agents.wiring.LLMProviderFactory.create", return_value=override_llm
    ) as mock_create:
        await _delegate(p, "ask P")

    mock_create.assert_called_once()
    llm_arg, providers_arg = mock_create.call_args[0]
    assert llm_arg.model == "sub-distinct-model", "el factory recibe el llm overrideado"
    assert "openrouter" in providers_arg, "el hijo hereda el registry providers del caller"
    # El llm del override sirvió el turno del hijo; el parent_llm solo delegate + final.
    assert override_llm.complete.call_count == 1
    assert parent_llm.complete.call_count == 2


async def test_sub_allow_list_restricts_child_schemas():
    """
    ``tools.allowed`` en el delta del sub recorta los schemas que ve el hijo a ese subset
    del toolkit del CALLER (los recursos siguen siendo del caller). delegate se excluye igual.
    """
    global_cfg = _make_global_config()
    sub_delta = {
        "id": "s",
        "name": "S",
        "description": "Sub acotado",
        "system_prompt": "Sos S.",
        "tools": {"allowed": ["extra_a"]},  # solo extra_a, aunque el caller tenga más
    }
    s_cfg = _make_agent_config(agent_id="s", delegation_enabled=True, allowed_targets=[])

    parent_llm = _scripted_parent_llm(
        target="s", task="t", child=_valid_child_response(summary="ok"), final="done"
    )
    p_cfg = _make_agent_config(agent_id="P", delegation_enabled=True, allowed_targets=["s"])
    extra_a = _make_dummy_tool("extra_a")
    extra_b = _make_dummy_tool("extra_b")
    p = _build_container(p_cfg, global_cfg, parent_llm, extra_tools=[extra_a, extra_b])
    s_container = _build_container(s_cfg, global_cfg, _make_scripted_llm([]))
    _wire_both(p, s_container, global_cfg, sub_delta=sub_delta)

    await _delegate(p, "ask P")

    child_calls = _child_turn_calls(parent_llm)
    assert len(child_calls) == 1, f"Debe haber 1 turno del hijo. Hubo: {len(child_calls)}"
    names = {
        sch.get("function", {}).get("name") for sch in (child_calls[0].kwargs.get("tools") or [])
    }
    # El caller tiene dummy_tool + delegate + extra_a + extra_b; la allow-list recorta a extra_a.
    assert names == {"extra_a"}, f"la allow-list debe recortar a extra_a. Got: {names}"
